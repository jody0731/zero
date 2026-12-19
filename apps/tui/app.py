"""The terminal client. A server watch owns session updates and a second
watch owns the index. Both deliver events to the Textual loop. Drafts and
the current selection stay local to this window.
"""

import base64
import subprocess
import sys
import threading
import time
import traceback
from datetime import datetime
from pathlib import Path

from textual import events
from textual.app import App
from textual.binding import Binding
from textual.content import Content
from textual.message import Message
from textual.screen import Screen
from textual.widgets import Static, TextArea

from operating_system import home_lock, logs
import paths
import settings
from apps.tui import config, controller, keybindings
from operating_system import audio, clipboard, native
from apps.tui.accounts_view import AccountsView
from apps.tui.auto_speak import AutoSpeak
from apps.tui.connect_view import (
    ServersView, with_model_window,
)
from apps.tui.activity_view import ActivityView
from apps.tui.controller import SessionInput
from apps.tui.design import CSS, THEMES
from apps.tui.dictation import Dictation
from apps.tui.dialogs import ChoiceView, HelpView, KeyCaptureView, PromptView, TextView
from apps.tui.requests import Requests
from apps.tui.session_view import SessionView
from apps.tui.session_list_view import SessionListView
from apps.tui.settings_view import SettingsView, status_view
from apps.tui.updates_view import UpdatesView
from apps.tui.widgets import ERRORS, MessageBox, Plain, Transcript, attention_line, placeholder
from apps.tui.workscheme_view import WorkschemePickerView
from client import render, session_list
from client.connection import ProtocolError
from client.follower import Follower


# Records a switch shows at most; a scroll to the top pages back by as many
MAX_RECORDS_SHOWN = 50

# In /fork's list: all of the conversation, not one of the user's messages
ALL_OF_IT = "all"

terminal = native("terminal")
# The progress line's spinner, a frame per draw
SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"


class ListWatch:
    """Keeps the session list current from its watch, across server restarts;
    after a `bye` "stopped" it waits until `resume()`."""

    def __init__(self, connection, changed):
        self.connection = connection
        self.changed = changed
        self.sessions = []
        self.leaving = threading.Event()
        self.stopped = False
        self.stream = None
        self.thread = None

    def start(self):
        self.stopped = False
        self.thread = threading.Thread(target=self.run, name="watch-list",
                                       daemon=True)
        self.thread.start()

    def run(self):
        while not self.leaving.is_set():
            stream = None
            by_id = {}
            try:
                # Keep the selected run named and restorable when its branch
                # leaves the active list. Both lists share this watch.
                stream = self.stream = self.connection.watch_list(archived=None)
                if self.leaving.is_set():
                    return
                for event in stream:
                    if self.leaving.is_set():
                        return
                    updated = session_list.apply_list_event(by_id, event)
                    if updated is not None:
                        self.changed(updated)
            except ERRORS + (ValueError,):
                pass
            finally:
                self.stream = None
                if stream is not None:
                    try:
                        stream.close()
                    except (OSError, ValueError):
                        pass
            if stream is not None and stream.bye == "stopped":
                self.stopped = True
                return
            self.leaving.wait(0.5)

    def resume(self):
        if self.stopped and not self.leaving.is_set():
            self.start()

    def stop(self):
        self.leaving.set()
        stream = self.stream
        if stream is not None:
            try:
                stream.close()
            except (OSError, ValueError):
                pass


class WorkFromThread(Message):
    """Work a thread hands the screen without waiting for it (call_from_thread
    would wait, and stall a switch that joins that thread)."""

    def __init__(self, work, *args):
        super().__init__()
        self.work = work
        self.args = args


class SilentRenderer:
    """The follower's renderer: the screen draws records itself."""

    def event(self, event):
        return []


class SafeClicks:
    """Textual 8.2's #6643: a click that lands while a
    Markdown widget updates (a reply streaming in, ten times a second) can be
    handed a paragraph the update has just detached, and Textual's text
    selection crashes on its missing parent, taking the CLI down. Such a
    click is dropped: what it pointed at is gone."""

    async def on_event(self, event):
        if isinstance(event, events.MouseDown) and self.lands_detached(event):
            return
        await super().on_event(event)

    def lands_detached(self, event):
        try:
            widget, _offset = self.screen.get_widget_and_offset_at(event.x, event.y)
        except Exception:
            return False
        return (widget is not None and not isinstance(widget, Screen)
                and widget.parent is None)


class ZeroApp(SafeClicks, App):
    CSS = CSS
    TITLE = "ZERO"
    BINDINGS = [
        Binding("ctrl+c", "interrupt", show=False, priority=True, id="interrupt"),
        Binding("ctrl+d", "leave", show=False, priority=True, id="leave"),
        Binding("ctrl+o", "sessions", show=False, priority=True, id="sessions"),
        Binding("alt+down", "next_needing_you", show=False, priority=True,
                id="next_needing_you"),
        Binding("alt+up", "previous_session", show=False, priority=True,
                id="previous_session"),
        Binding(keybindings.ACTIONS["follow_up"].keys, "follow_up", show=False,
                priority=True, id="follow_up"),
    ]

    def __init__(self, connection, cwd, mode=None, model=None, defaults=None,
                 older=lambda: False, session=None, show_list=False, notice=None,
                 network=None, status_target=None):
        super().__init__()
        self.connection = connection
        self.cwd = cwd
        self.mode = mode
        self.network = network
        self.model = model
        self.defaults = defaults or {}
        self.older = older
        self.first = session
        self.status_target = status_target
        self.show_list = show_list
        # Why this view opened again (reopening): said once it's up
        self.notice = notice
        self.client = SessionInput(connection, None, mode, model, workspace=cwd,
                                   network=network)
        self.follower = None
        self.thread = None
        self.back = []
        # Only unsent editor contents live here, scoped to their destination.
        self.drafts = {}
        self.oldest = None
        self.last_key = 0.0
        # The ask whose box is open: once open, it stays until the ask closes
        self.boxed = None
        # The box's choice Enter sends when nothing is typed
        self.picked = 0
        # Which follower is current: a stopped one's late events are dropped
        self.generation = 0
        self.lists = ListWatch(connection, lambda rows: self.run_on_screen(self.publish_sessions, rows))
        self.projects = []
        self.mcp_pending_logins = {}
        # Every request to the server goes through it, off the drawing thread
        self.requests = Requests(self.run_on_screen)
        # The session an `open` was last asked for: an earlier one's answer
        # that comes in after is dropped
        self.opening = None
        self.staged_attachments = []
        self.skill_catalogs = {}
        self.skill_request = None
        self.dictation_state = None
        self.auto_speak = AutoSpeak(self)
        self.view = SessionView()
        # config.toml's settings (/settings); a broken file is said, not used
        self.config_error = None
        self.update_available = False
        self.update_check = 0
        # What this ZERO doesn't know of the file, said once it opens
        self.config_notes = []
        try:
            self.config = config.load(notes=self.config_notes)
        except settings.SettingsError as error:
            self.config = {**config.DEFAULTS, "keys": {}}
            self.config_error = str(error)
        self.keys = keybindings.current_keys(self.config["keys"])

    # Starting and leaving

    async def on_mount(self):
        self.apply_settings()
        # Mounted before anything is drawn into it
        await self.push_screen(self.view)
        self.view.query_one("#reply", MessageBox).pick = self.pick_key
        if self.config_error:
            self.note(f"ZERO: {self.config_error}; running on the defaults.")
        for note in self.config_notes:
            self.note(f"ZERO: {note}.")
        if self.notice:
            self.note(self.notice)
        self.lists.start()
        self.refresh_projects()
        if self.first is not None:
            self.open(self.first, remember=False)
        else:
            self.new_session(self.client.workspace)
        if self.show_list:
            self.action_sessions()
        if self.status_target:
            if not self.opening:
                self.open_status_target()
        elif self.model is None:
            self.offer_connect()
        if self.defaults.get("updates"):
            self.update_status()
        self.set_interval(0.25, self.draw)
        self.focus_input()

    def open_status_target(self):
        target, self.status_target = self.status_target, None
        self.push_screen(status_view(self, defaults=self.client.session is None, target=target))

    def update_status(self, attempt=0):
        serial = self.update_check

        def settled(reply):
            if serial != self.update_check:
                return
            self.update_available = reply["engine"]["available"] or reply["shell"]["available"]
            if reply.get("checking") and attempt < 3:
                self.set_timer(2 ** (attempt + 1), lambda: self.update_status(attempt + 1)
                               if self.update_check == serial else None)

        self.request(self.connection.updates, then=settled, failed=ignored, lane="lookup")

    def offer_connect(self):
        self.request(self.connection.servers, then=self.connect_offered,
                     failed=ignored)

    def connect_offered(self, reply):
        # A delayed setup reply cannot take focus from a resumed session or an editor.
        if self.screen is not self.view or self.first is not None or self.client.session:
            return
        state = reply.get("readiness")
        if state in ("no_usable_route", "routes_without_default"):
            self.push_screen(ServersView(self, first=True, listed=reply))
        elif state == "default_needs_repair":
            self.note("Check your default in /settings → Connections. " + reply["not_ready_reason"])
        elif state == "temporarily_unverified":
            self.note("Couldn’t verify your connection yet. /settings → Connections can check again.")

    def connected(self, model):
        """A model connected from "Connect a model": the session view is
        back, and new sessions start on it."""
        self.note(f"ZERO: connected {model}. Write your first message.")
        self.draw()
        self.focus_input()

    def on_unmount(self):
        self.stop_dictation_capture(cancel=True)
        self.lists.stop()
        self.stop_following()
        self.requests.stop()

    def request(self, work, then=None, failed=None, *, lane="normal"):
        """`work()`, a call to the server, on the requests thread, never the
        drawing one (design rule 12); `then(result)` back on the screen, and
        an error `failed`'s, said in the transcript by default."""
        self.requests.submit(work, then, failed or self.failed, lane=lane)

    def action_leave(self):
        self.exit(self.client.eof())

    # The session in view

    def row(self, sid=None):
        sid = sid or self.client.session
        for row in self.lists.sessions:
            if row["id"] == sid:
                return row
        return None

    @property
    def transcript(self):
        return self.view.query_one(Transcript)

    def draft_key(self):
        # At startup the composer already addresses the requested session,
        # even while the first page of its history is still on the wire.
        return self.client.session or self.first or (self.client.workspace, self.client.project_id)

    def edit_draft(self, key, edit):
        """Deliver delayed results to the original composer, including while it is away."""
        if key != self.draft_key():
            self.drafts[key] = edit(*self.drafts.get(key, ("", [])))
            return False
        field = self.view.query_one("#message", MessageBox)
        text, self.staged_attachments = edit(field.value, self.staged_attachments)
        if text != field.value:
            field.value = text
        self.draw()
        return True

    def switch_composer(self, session, *, workspace=None, project_id=None):
        """Keep drafts in memory across session switches, never across recipients."""
        before = self.draft_key()
        self.first = None
        after = session or (workspace, project_id)
        if before == after:
            return
        self.stop_dictation_capture()
        field = self.view.query_one("#message", MessageBox)
        if field.value or self.staged_attachments:
            self.drafts[before] = (field.value, self.staged_attachments)
        field.value, self.staged_attachments = self.drafts.pop(after, ("", []))

    def open(self, sid, remember=True, restore_attachments=None, *, restore_text=None):
        """Show a session: its last MAX_RECORDS_SHOWN records, a line for the earlier
        ones, which a scroll to the top brings in, then it goes live."""
        self.auto_speak.interrupt()
        self.opening = sid
        known = self.row(sid)

        def fetch():
            row = known or find(self.connection.sessions(), sid)
            records, gap = self.connection.history(sid, after=0,
                                                   limit=MAX_RECORDS_SHOWN)
            return row, records, gap

        def failed(error):
            if self.opening == sid:
                self.opening = None
                if self.first is not None:
                    self.switch_composer(None, workspace=self.client.workspace)
                self.failed(error)

        def opened(found):
            if self.opening == sid:
                if remember and self.client.session and self.client.session != sid:
                    self.back.append(self.client.session)
                self.show(sid, *found, restore_attachments=restore_attachments)
                if self.status_target:
                    self.open_status_target()
                if restore_text is not None:
                    self.fill_input(restore_text)

        self.request(fetch, then=opened, failed=failed)

    def show(self, sid, row, records, gap, *, restore_attachments=None):
        """An opened session's records, fetched (open)."""
        if sid != self.opening:
            return
        self.opening = None
        self.stop_following()
        self.switch_composer(sid)
        self.client = SessionInput(self.connection, sid, workspace=row["workspace"])
        self.client.is_python_run = bool(row.get("workscheme"))
        transcript = self.transcript
        transcript.clear()
        if gap:
            transcript.line(earlier_line(gap), classes=EARLIER_CLASSES)
        for record in records:
            self.client.event({"record": record})
            transcript.add(record, self.connection.source, follow=False)
        self.oldest = records[0]["seq"] if records else None
        self.loading = False
        if self.client.ask is None and row.get("ask") is None and (
            row["state"] in ("idle", "failed")
        ):
            self.client.running = False
        after = records[-1]["seq"] if records else 0
        self.follow(after)
        self.mark_seen(after)
        self.boxed = None
        if restore_attachments:
            self.hydrate_attachments(restore_attachments, session=sid)
        self.refresh_skill_completions()
        self.offer_commands()
        self.draw()
        self.focus_input()

    def refresh_projects(self):
        """Fetch registered projects asynchronously off the drawing thread."""
        if not hasattr(self.connection, "projects"):
            return

        def work():
            reply = self.connection.projects()
            if isinstance(reply, dict):
                return list(reply.get("projects") or ())
            return list(reply or ())

        self.request(work, then=self._projects_came, failed=ignored)

    def _projects_came(self, projects):
        self.projects = list(projects or ())
        if isinstance(self.screen, SessionListView) and self.screen.is_mounted:
            self.screen.draw(preserve=True)

    def prompt_add_project(self):
        """Prompt for folder path and optional name, then add via project/add."""
        def got_root(root_text):
            if root_text is None or not root_text.strip():
                return
            root = controller.resolve_workspace(root_text, self.cwd)

            def got_name(name_text):
                name = (name_text or "").strip() or None
                self.request(
                    lambda: self.connection.add_project(root, name=name),
                    then=lambda reply: (
                        self.notify(
                            f"Added project {(reply.get('project') or reply)['name']}."
                        ),
                        self.refresh_projects(),
                    ),
                )

            self.ask_line("Project name (optional)", Path(root).name, got_name)

        self.ask_line("Project folder path", self.cwd, got_root)

    def handle_project_command(self, rest):
        """Handle `/project [add|rename|remove|new ...]` slash command."""
        import shlex

        try:
            parts = shlex.split(rest) if rest else []
        except ValueError:
            parts = rest.split()
        if not parts:
            choices = ["Add project…"]
            values = [("add", None)]
            for proj in self.projects:
                choices.append(f"+ New session in {proj['name']} ({proj['root']})")
                values.append(("new", proj))
                choices.append(f"Rename project: {proj['name']}")
                values.append(("rename", proj))
                choices.append(f"Remove project: {proj['name']}")
                values.append(("remove", proj))

            def picked(choice):
                if choice is None:
                    return
                action, proj = choice
                if action == "add":
                    self.prompt_add_project()
                elif action == "new":
                    self.new_session(proj["root"], project_id=proj["project_id"])
                elif action == "rename":
                    self.ask_line(
                        f"New name for project {proj['name']}",
                        proj["name"],
                        lambda text: self.request(
                            lambda: self.connection.rename_project(proj["project_id"], text),
                            then=lambda _: self.refresh_projects(),
                        ),
                    )
                elif action == "remove":
                    self.request(
                        lambda: self.connection.remove_project(proj["project_id"]),
                        then=lambda _: self.refresh_projects(),
                    )

            self.push_screen(ChoiceView("Projects", choices, values=values), picked)
            return

        sub = parts[0].lower()
        if sub == "add":
            if len(parts) < 2:
                self.prompt_add_project()
                return
            root = controller.resolve_workspace(parts[1], self.cwd)
            name = " ".join(parts[2:]).strip() or None
            self.request(
                lambda: self.connection.add_project(root, name=name),
                then=lambda reply: (
                    self.note(
                        f"Added project {(reply.get('project') or reply)['name']}."
                    ),
                    self.refresh_projects(),
                ),
            )
            return

        def find_project(token):
            for proj in self.projects:
                if proj["project_id"] == token or proj["name"].lower() == token.lower():
                    return proj
            return None

        if sub == "new" and len(parts) >= 2:
            proj = find_project(parts[1])
            if proj is None:
                self.note(f"ZERO: no project {parts[1]!r}.")
                return
            self.new_session(proj["root"], project_id=proj["project_id"])
            return
        if sub == "rename" and len(parts) >= 3:
            proj = find_project(parts[1])
            if proj is None:
                self.note(f"ZERO: no project {parts[1]!r}.")
                return
            new_name = " ".join(parts[2:]).strip()
            self.request(
                lambda: self.connection.rename_project(proj["project_id"], new_name),
                then=lambda _: (
                    self.note(f"Renamed project to {new_name}."),
                    self.refresh_projects(),
                ),
            )
            return
        if sub == "remove" and len(parts) >= 2:
            proj = find_project(parts[1])
            if proj is None:
                self.note(f"ZERO: no project {parts[1]!r}.")
                return
            self.request(
                lambda: self.connection.remove_project(proj["project_id"]),
                then=lambda _: (
                    self.note(f"Removed project {proj['name']}."),
                    self.refresh_projects(),
                ),
            )
            return
        self.note("Use /project, /project add PATH [NAME], /project new NAME, /project rename NAME NEW, or /project remove NAME.")

    def new_session(self, workspace, project_id=None):
        if self.client.session:
            self.back.append(self.client.session)
        self.stop_following()
        self.opening = None
        self.switch_composer(None, workspace=workspace, project_id=project_id)
        self.client = SessionInput(
            self.connection, None, self.mode, self.model, workspace=workspace,
            network=self.network, project_id=project_id,
        )
        self.oldest = None
        self.transcript.clear()
        self.refresh_skill_completions()
        self.offer_commands()
        self.draw()

    def publish_sessions(self, rows):
        # Publish and redraw together on Textual's loop. A title and its
        # archive action must always describe the same list revision.
        self.lists.sessions = rows
        self.listed()

    def listed(self):
        """A new session list from the server: every view that shows it is
        drawn again, the list itself too when it is the one showing."""
        if (sid := self.client.session) and (row := self.row(sid)):
            listed_workspace = row.get("workspace")
            if listed_workspace and listed_workspace != self.client.workspace:
                self.client.workspace = listed_workspace
                self.skill_request = None
                self.refresh_skill_completions()
                if self.is_running and self.screen is self.view:
                    self.offer_commands()
        self.draw()
        if isinstance(self.screen, SessionListView) and self.screen.is_mounted:
            self.screen.draw(preserve=True)
        if isinstance(self.screen, ActivityView) and self.screen.is_mounted:
            self.screen.listed()

    def run_on_screen(self, work, *args):
        """Run `work(*args)` on the screen's loop; safe from any thread."""
        self.post_message(WorkFromThread(work, *args))

    def on_work_from_thread(self, message):
        # Textual can deliver a final watch event after removing all screens.
        if self.is_running and self.screen_stack and self.view.is_attached:
            message.work(*message.args)

    def follow(self, after):
        self.generation += 1
        generation = self.generation
        self.follower = Follower(
            self.connection, self.client, SilentRenderer(), after=after,
            emit=lambda line: self.run_on_screen(self.followed_line, generation, line),
            on_event=lambda event: self.run_on_screen(self.followed, event, generation),
        )
        self.thread = threading.Thread(target=self.follower.run,
                                       name="watch-client", daemon=True)
        self.thread.start()

    def stop_following(self):
        """The follower is told to stop and ends on its own thread, never
        waited for here: what it hands on late carries an old generation
        and is dropped."""
        self.auto_speak.interrupt()
        self.auto_speak = AutoSpeak(self)
        self.generation += 1
        if self.follower is not None:
            self.follower.stop()
        self.follower = self.thread = None

    def followed_line(self, generation, line):
        if generation == self.generation:
            self.note(line)

    def followed(self, event, generation=None):
        if generation is not None and generation != self.generation:
            return
        if event.get("auto_speak"):
            self.auto_speak.event(event["auto_speak"])
            return
        record = event.get("record")
        if record and render.entries.is_turn_start(record):
            self.auto_speak.interrupt()
            self.auto_speak.turn = record["seq"]
        kind = render.entries.entry_type(record) if record is not None else None
        if kind == "sessions/rewind_note":
            # The conversation went back: its view is the branch it left
            self.open(self.client.session, remember=False)
            return
        if kind == "media/speech_cache":
            return
        if record is not None:
            self.transcript.add(record, self.connection.source)
            if kind in ("sessions/turn_end", "sessions/ask"):
                self.mark_seen(record["seq"])
        if "draft" in event:
            self.transcript.draft(event["draft"])
        elif "draft_delta" in event:
            self.transcript.draft_delta(event["draft_delta"])
        elif "settled" in event:
            self.transcript.undraft()
        if "withdrawn" in event:
            self.restore_withdrawn(self.client)
        self.draw()

    def stopped(self, client, receipt):
        if client is self.client:
            client.event({"withdrawn": receipt.get("withdrawn", [])})
            self.restore_withdrawn(client)
            self.draw()

    def restore_withdrawn(self, client):
        messages = client.take_withdrawn()
        if not messages:
            return
        for message in messages:
            self.transcript.unsend(message["id"])
        attachments = [
            aid for message in messages for aid in message.get("attachments") or ()
        ]
        self.hydrate_attachments(attachments, session=client.session)
        lines = [message["text"] for message in messages if message.get("text")]
        if lines:
            field = self.view.query_one("#message", MessageBox)
            field.value = "\n\n".join(filter(None, [*lines, field.value]))

    def mark_seen(self, seq):
        sid = self.client.session
        if sid is None:
            return
        self.request(lambda: self.connection.mark_seen(sid, seq), failed=ignored)

    def note(self, text):
        self.transcript.line(text)

    # Lines and commands

    def skill_catalog_key(self):
        return self.client.session, str(self.client.workspace or self.cwd)

    def refresh_skill_completions(self):
        key = self.skill_catalog_key()
        if self.skill_request is not None and self.skill_request[0] == key:
            return
        pending = (key, object())
        self.skill_request = pending
        sid, workspace = key
        request = {"message": "skills/list"}
        if sid:
            request["session"] = sid
        else:
            request["workspace"] = workspace

        def loaded(skills):
            if self.skill_request != pending:
                return
            self.skill_request = None
            if key != self.skill_catalog_key():
                return
            self.skill_catalogs[key] = skills
            if self.is_running and self.screen is self.view:
                self.offer_commands()

        self.request(lambda: self.connection.call(request)["skills"],
                     then=loaded, failed=lambda error: loaded(()))

    def offer_commands(self):
        field = self.view.query_one("#message", MessageBox)
        skills = self.skill_catalogs.get(self.skill_catalog_key(), ())
        self.view.offer([] if self.box_showing() else controller.completions(field.text, skills))

    def on_text_area_changed(self, event):
        if self.is_running and event.text_area.id == "message" and event.text_area.is_attached:
            self.last_key = time.monotonic()
            text = event.text_area.text
            if text.startswith("/") and (text == "/" or self.skill_catalog_key() not in self.skill_catalogs):
                self.refresh_skill_completions()
            self.offer_commands()

    def on_message_box_submitted(self, event):
        if not self.is_running or not event.input.is_attached:
            return
        if event.input.id == "message":
            chosen = self.view.chosen()
            if chosen is not None:
                event.input.value = chosen
            self.submit(event.input)
        elif event.input.id == "reply":
            kind = render.entries.field(self.client.ask, "kind")
            event.input.value = ""
            if kind == "secret":
                self.credential_input()
            elif kind == "sign_in" or not event.value.strip():
                self.choose(self.picked)
            else:
                self.send(event.value, reply=True)

    def pick_key(self, key):
        """↑/↓ move among the box's choices, a number picks one; True when the
        key was the box's."""
        if not self.box_showing():
            return False
        offered = controller.choices(self.client.ask)
        if not offered:
            return False
        if key in ("up", "down"):
            step = -1 if key == "up" else 1
            self.picked = (self.picked + step) % len(offered)
            self.draw()
            return True
        if key.isdigit() and 1 <= int(key) <= len(offered):
            self.choose(int(key) - 1)
            return True
        return False

    def choose(self, index):
        """Send the selected choice through the protocol for its ask."""
        ask = self.client.ask or {}
        kind = render.entries.field(ask, "kind")
        if kind == "secret":
            self.credential_input()
            return
        offered = controller.choices(ask)
        if not 0 <= index < len(offered):
            return
        choice, label = offered[index]
        if kind == "sign_in":
            self.sign_in_done(cancel=choice == "cancel")
        else:
            self.send(label, reply=True, choice=choice)

    def sign_in_done(self, *, cancel):
        payload = {
            "message": "computer/sign_in_done", "session": self.client.session,
            "ask": render.entries.ask_id(self.client.ask), "cancel": cancel,
        }
        self.request(lambda: self.connection.call(payload))

    def credential_input(self):
        ask = self.client.ask or {}
        ask_fields = render.entries.fields_of(ask)
        ask_identifier = render.entries.ask_id(ask)
        sid = self.client.session
        parts = list(ask_fields.get("choices", []))
        values = {}

        def submit(cancel=False):
            def work():
                try:
                    return self.connection.credentials_answer(sid, ask_identifier, values=values, cancel=cancel)
                finally:
                    values.clear()

            self.request(work)

        def next_part():
            if not parts:
                submit()
                return
            part = parts.pop(0)

            def supplied(value):
                if value is None:
                    values.clear()
                    submit(cancel=True)
                elif not value:
                    parts.insert(0, part)
                    next_part()
                else:
                    values[part] = value
                    next_part()

            title = ask_fields.get("about") or "Private information"
            instructions = ask_fields.get("why", "") if ask_fields.get("about") else ""
            field = (ask_fields.get("choice_labels") or {}).get(part, part)
            text = "\n\n".join(filter(None, (title, instructions, field,
                ask_fields.get("storage_notice"), "The value stays outside the conversation.")))
            self.push_screen(PromptView(text, secret=True), supplied)

        next_part()

    def action_follow_up(self):
        focused = self.focused
        if isinstance(focused, MessageBox) and focused.id == "message":
            self.submit(focused, follow_up=True)

    def submit(self, field, follow_up=False):
        text = field.value
        found = controller.command(text)
        follow_up = follow_up or bool(self.defaults.get("queue_messages"))
        capture = self.dictation_state
        if capture and not (found and found[0] == "/dictate"):
            if capture.submission is None:
                capture.submission = text, self.staged_attachments.copy(), follow_up
                capture.stop()
            return
        if found is not None:
            field.value = ""
            self.command(*found)
            return
        if self.client.leaves(text):
            field.value = ""
            self.action_leave()
            return
        self.send(text, follow_up, composer=field)

    def send(self, text, follow_up=False, reply=False, choice=None, *, composer=None):
        self.auto_speak.interrupt()
        if not reply and self.client.is_python_run:
            self.notify("Open /agents to message an agent. This view follows a Python run.")
            return
        recipient = self.draft_key()
        staged = [] if reply else list(self.staged_attachments)
        if not text.strip() and not staged:
            return
        client = self.client
        target = render.entries.ask_id(client.ask) if reply and client.ask else None
        if reply and target is None:
            return
        if not reply and self.opening is not None:
            self.notify("Opening the session. Your message is in the composer.")
            return
        attachment_ids = [item["attachment_id"] for item in staged]
        sends = None
        number = None
        if not reply:
            if client.composer_sends is None:
                client.composer_sends = controller.ComposerSends()
            sends = client.composer_sends
            number = sends.add(owns_text=composer is not None)
            if composer is not None:
                composer.value = ""
            if attachment_ids:
                submitted_ids = set(attachment_ids)
                self.staged_attachments = [
                    item for item in self.staged_attachments
                    if item["attachment_id"] not in submitted_ids
                ]
            self.draw()

        def check(options):
            if not reply and not client.running:
                self.check_effort(client, options)

        def work():
            if sends is not None and sends.creation_failed:
                return False, None
            # Asked here, in turn: a line before it may have made the session
            made = client.session is None
            try:
                answer = client.line(
                    text, follow_up=follow_up, choice=choice,
                    reply_to=target, check=check,
                    attachments=attachment_ids or None,
                )
            except Exception:
                if made and sends is not None:
                    sends.creation_failed = True
                raise
            return made, answer

        def complete():
            if sends is not None:
                sends.pending_count -= 1
                if not sends.pending_count:
                    client.composer_sends = None

        def rejected(error=None):
            complete()
            restored = sends is not None and (composer is not None or bool(staged))
            if restored:
                def restore(draft, attachments):
                    return sends.restore(
                        number, text if composer is not None else "", staged, draft, attachments,
                    )

                if not self.edit_draft(client.session or recipient, restore):
                    self.notify("Send failed. Draft restored in its original session.", severity="warning")
                    return
            if error is not None and client is self.client:
                self.failed(error, draft_restored=restored)

        def finished(result):
            made, answer = result
            if answer is None:
                rejected()
                return
            complete()
            self.sent(client, text, made, answer, attachments=staged)

        self.request(work, then=finished, failed=rejected, lane="normal")

    def check_effort(self, client, options):
        """Check the route of a first message or the session's next turn."""
        session = options["session"]
        reset = None
        if session is None:
            model = options["model"] or self.session_value("model")
            effort = options.get("thinking_effort")
            if model and effort is None:
                listed, _ = self.connection.settings()
                effort = next((row["value"] for row in listed
                               if row["name"] == "thinking_effort"), None)
        else:
            runs = self.connection.runs_with(session)
            model, effort = runs.get("model"), runs.get("thinking_effort")
        if model:
            capabilities = self.connection.features(model, cached_only=True, tools=True)
            problem = controller.thinking_problem(
                capabilities, effort or "default",
            )
            if (session is None and options["model"] and "thinking_effort" not in options
                    and effort not in (None, "default")
                    and render.effort_support(capabilities, effort) is False
                    and not controller.thinking_problem(capabilities, "default")):
                options["thinking_effort"] = "default"
                problem = None
                reset = f"Thinking effort reset from {effort} to Default for {model}."
            if problem:
                raise ProtocolError(problem)
        if client is not self.client or self.opening is not None:
            raise ProtocolError("The session changed while checking the model.")
        if reset is not None:
            self.run_on_screen(self.note, reset)

    def sent(self, client, text, made, answer, *, attachments=()):
        """A line the server took: shown as said, and followed."""
        if answer is None or client is not self.client:
            return
        handled_as = answer.get("handled_as")
        mark = {"steered": "steer", "queued": "queued"}.get(handled_as)
        identifier = answer.get("id")
        if handled_as != "reply" and not client.was_withdrawn(identifier):
            self.transcript.sent(
                text, identifier, mark, attachments=attachments,
            )
        self.resume_following(made=made)

    def resume_following(self, *, made=False):
        if made or self.follower is None or not self.follower.is_running():
            # A new session starts at the beginning; an old one has a cursor.
            after = self.follower.after if self.follower and not made else 0
            self.follow(after)
        self.lists.resume()
        self.draw()

    def failed(self, error, *, draft_restored=False):
        """A request that went wrong, said in the transcript and popped up
        (a dim line among a turn's output goes unseen): the client stays
        up whatever a command or a line runs into."""
        if isinstance(error, ERRORS):
            said = f"ZERO: {error}"
        else:
            said = f"ZERO: {type(error).__name__}: {error}"
        if draft_restored:
            said += " Draft restored."
        self.note(said)
        self.notify(said, severity="warning")

    def command(self, name, rest):
        sid = self.client.session
        try:
            if name in ("/quit", "/bye"):
                self.action_leave()
            elif name == "/help":
                self.push_screen(HelpView())
            elif name == "/settings":
                self.push_screen(SettingsView(self))
            elif name == "/update":
                self.push_screen(UpdatesView(self, check=True))
            elif name == "/accounts":
                self.push_screen(AccountsView(self))
            elif name == "/project":
                self.handle_project_command(rest)
            elif name == "/orchestration":
                self.push_screen(WorkschemePickerView(self, filter_name=rest))
            elif name == "/init":
                self.send(controller.INIT)
            elif name == "/new":
                self.ask_line(f"New workspace (empty for {session_list.workspace_root(self.cwd)})", self.cwd,
                              lambda text: self.new_session(
                                  controller.resolve_workspace(text, self.cwd)))
            elif name == "/sessions":
                self.action_sessions()
            elif name == "/mode":
                if rest:
                    self.switch(mode=rest)
                else:
                    self.pick_permission(
                        "mode", "Mode, from the next turn",
                        lambda mode: mode and self.switch(mode=mode),
                        self.session_value("mode"),
                    )
            elif name == "/network":
                if rest:
                    networks = [row["name"] for row in self.network_rows()]
                    self.switch(network=controller.network_named(rest, networks))
                else:
                    self.push_screen(SettingsView(self, focus_setting="network"))
            elif name == "/model":
                if rest:
                    with_model_window(self, rest, lambda: self.switch(model=rest))
                else:
                    # The model and its thinking, as in /settings
                    self.push_screen(SettingsView(self, place="model"))
            elif name == "/cd":
                here = self.session_value("workspace") or self.cwd
                if rest:
                    self.switch(workspace=controller.resolve_workspace(rest, here))
                else:
                    def chosen(text):
                        folder = controller.resolve_workspace(text, here)
                        self.switch(workspace=folder)

                    self.ask_line("Folder its commands run in", here, chosen)
            elif name == "/attach":
                self.handle_attach(rest)
            elif name == "/dictate":
                self.handle_dictate(rest)
            elif name == "/speak":
                self.handle_speak(rest)
            elif sid is None:
                self.note("This session isn't made yet: send a message first.")
            elif name == "/continue":
                client = self.client
                self.request(lambda: self.connection.continue_session(sid),
                             then=lambda reply: self.continued(client, reply))
            elif name == "/rename":
                if rest:
                    self.request(lambda: self.connection.rename(sid, rest))
                else:
                    title = (self.row() or {}).get("title", "")
                    self.ask_line("New title", title, lambda text: self.request(
                        lambda: self.connection.rename(sid, text)))
            elif name == "/compact":
                self.request(lambda: self.connection.compact(sid, rest or None),
                             then=lambda reply: self.note(
                                 render.COMPACTING[reply["compacting"]]))
            elif name == "/rewind":
                self.pick_message(
                    sid, "Rewind to before which of your messages? Its text goes "
                    "back into the input; files stay as they are.", self.rewind_to,
                )
            elif name == "/fork":
                self.pick_message(
                    sid, "A new session from this conversation, up to before "
                    "which of your messages?", self.fork_from, whole=True,
                )
            elif name == "/archive":
                archived = not (self.row() or {}).get("archived", False)
                options = {"branch": True} if self.client.is_python_run else {}
                self.request(lambda: self.connection.archive(sid, archived, **options),
                             then=lambda _: self.note(
                                 "Archived: hidden from the list." if archived
                                 else "Back in the list."))
            elif name == "/delete":
                self.confirm_delete(sid)
            elif name == "/copy":
                if self.client.last_reply:
                    self.copy(self.client.last_reply)
                else:
                    self.note("No answer to copy yet.")
            elif name == "/permissions":
                if sid is None:
                    self.note("ZERO: no session yet.")
                    return
                self.request(lambda: self.connection.grants(sid),
                             then=lambda grants: self.granted(sid, grants, rest))
            elif name in ("/agents", "/boards"):
                self.push_screen(ActivityView(self, name[1:].capitalize()))
            elif name == "/jobs":
                self.request(lambda: self.connection.jobs(sid),
                             then=lambda jobs: self.listed_jobs(sid, jobs))
        except Exception as error:
            self.failed(error)

    def continued(self, client, reply):
        if client is not self.client:
            return
        self.transcript.sent("/continue", reply.get("id"))
        self.resume_following()

    def granted(self, sid, grants, rest):
        """/permissions: the session's grants shown, or one taken back."""
        words = rest.split()
        if len(words) == 2 and words[0] == "forget" and words[1].isdigit():
            index = int(words[1]) - 1
            if not 0 <= index < len(grants):
                self.note(f"ZERO: no permission {words[1]}.")
                return
            grant = grants[index]
            self.request(lambda: self.connection.forget_grant(sid, grant["id"]),
                         then=lambda _: self.note(
                             f"ZERO: taken back: {grant['description']}."))
            return
        self.push_screen(TextView("Permissions", render.grants_text(grants)))

    def listed_jobs(self, sid, jobs):
        if sid == self.client.session and self.screen is self.view:
            self.push_screen(ActivityView(self, "Tasks", jobs=jobs))

    def pick_message(self, sid, label, then, whole=False):
        """A list of the user's messages on the conversation's current branch,
        newest first, to rewind or fork from; `whole`: all of it on top."""
        self.request(lambda: self.connection.user_messages(sid),
                     then=lambda messages: self.offer_messages(
                         sid, label, then, whole, messages))

    def offer_messages(self, sid, label, then, whole, messages):
        if not messages and not whole:
            self.note("No message of yours to go back to yet.")
            return
        choices, values = [], []
        if whole:
            choices.append("All of the conversation")
            values.append(ALL_OF_IT)
        for found in messages:
            when = datetime.fromisoformat(found["time"]).strftime("%d %b %H:%M")
            lines = found["text"].strip().splitlines() or [""]
            choices.append(f"{when}  {lines[0][:70]}")
            values.append(found["seq"])
        self.push_screen(ChoiceView(label, choices, values=values),
                         lambda value: value is not None and then(sid, value))

    def handle_attach(self, rest):
        """Stage a local file for the next message, or remove/clear staged chips."""
        action, value, force = controller.parse_attach_args(rest)
        if action == "empty":
            self.note(
                "Use /attach PATH [--force], /attach remove N, or /attach clear."
            )
            return
        if action == "clear":
            self.staged_attachments = []
            self.draw()
            return
        if action == "remove":
            if value.isdigit():
                index = int(value) - 1
                if 0 <= index < len(self.staged_attachments):
                    removed = self.staged_attachments.pop(index)
                    self.notify(f"Removed {removed.get('name', 'attachment')}.")
                    self.draw()
                    return
            self.notify(f"No attachment {value}.", severity="warning")
            return
        base = self.session_value("workspace") or self.cwd
        resolved = controller.resolve_workspace(value, base)
        self.stage_file(resolved, force=force)

    def stage_file(self, resolved, *, force=False):
        """Stage `resolved` on the non-blocking upload lane with soft-cap dialog."""
        client = self.client
        recipient = self.draft_key()

        def staged(attachment):
            if attachment.get("attachment_id"):
                self.edit_draft(
                    client.session or recipient,
                    lambda text, items: (text, controller.merge_attachments(items, [attachment])),
                )

        def failed(error):
            if (client.session or recipient) != self.draft_key():
                self.notify(f"Attachment failed in the previous session. {error}", severity="warning")
                return
            if isinstance(error, ProtocolError) and error.over_limit and not force:
                name = Path(resolved).name
                self.push_screen(
                    ChoiceView(
                        f"{name} exceeds limit.",
                        ["Attach anyway", "Cancel"],
                    ),
                    lambda choice: (
                        choice == "Attach anyway"
                        and (client.session or recipient) == self.draft_key()
                        and self.stage_file(resolved, force=True)
                    ),
                )
                return
            self.failed(error)

        self.request(
            lambda: self.connection.add_attachment(
                resolved, allow_over_limit=force,
            ),
            then=staged,
            failed=failed,
            lane="upload",
        )

    def hydrate_attachments(self, ids, session=None):
        """Stage restored IDs now, then fill in metadata for their chips."""
        client = self.client
        wanted = list(dict.fromkeys(aid for aid in ids if isinstance(aid, str) and aid))
        if not wanted:
            return
        staged = {item["attachment_id"]: item for item in self.staged_attachments}
        placeholders = {
            aid: {"attachment_id": aid, "name": aid, "size_bytes": 0}
            for aid in wanted if aid not in staged
        }
        restored = [staged[aid] if aid in staged else placeholders[aid] for aid in wanted]
        self.staged_attachments = controller.merge_attachments(restored, self.staged_attachments)
        if not placeholders:
            return

        def work():
            loaded = {}
            for aid in placeholders:
                try:
                    loaded[aid] = self.connection.get_attachment(aid, session=session)
                except ERRORS:
                    continue
            return loaded

        def done(loaded):
            if client is not self.client:
                return
            for index, item in enumerate(self.staged_attachments):
                aid = item["attachment_id"]
                if placeholders.get(aid) is item and aid in loaded:
                    self.staged_attachments[index] = loaded[aid]
            self.draw()

        self.request(work, then=done, failed=ignored, lane="upload")

    def dictation_writer(self):
        """Replace only our own interim text, preserving edits made while listening."""
        client = self.client
        recipient = self.draft_key()
        prior = prefix = ""

        def write(transcript):
            clean = transcript.strip()
            if not clean:
                return

            def append(text, items):
                nonlocal prior, prefix
                if prior and text.startswith(prior):
                    suffix = text[len(prior):]
                else:
                    prefix = text + (" " if text and not text[-1].isspace() else "")
                    suffix = ""
                prior = prefix + clean
                return prior + suffix, items

            self.edit_draft(client.session or recipient, append)

        return write

    def stop_dictation_capture(self, *, cancel=False):
        state = self.dictation_state
        if state is None:
            return
        self.dictation_state = None
        state.stop(cancel=cancel)

    def handle_dictate(self, rest):
        """Live mic dictation or file-path fallback into the editable input."""
        self.auto_speak.interrupt()
        arg = (rest or "").strip()
        if arg.lower() == "cancel":
            if self.dictation_state is None:
                self.notify("No active dictation.")
                return
            self.stop_dictation_capture(cancel=True)
            return
        if arg.lower() == "stop" or (not arg and self.dictation_state is not None):
            if self.dictation_state is None:
                self.notify("No active dictation.")
                return
            self.dictation_state.stop()
            return
        if arg:
            base = self.session_value("workspace") or self.cwd
            resolved = controller.resolve_workspace(arg, base)
            sid = self.client.session
            model = self.session_value("model")
            write = self.dictation_writer()

            def transcribe_file():
                return self.connection.transcribe_audio(
                    path=resolved, session=sid, model=model,
                )

            def done(reply):
                text = reply.get("text", "")
                if text.strip():
                    write(text)
                else:
                    self.notify("No speech detected.")

            self.request(
                transcribe_file, then=done, failed=self.failed, lane="upload",
            )
            return

        cap_kind, _ = audio.capture_binary()
        if not cap_kind:
            self.note(
                "No local mic recorder found. "
                "Use /dictate PATH to transcribe an audio file."
            )
            return

        sid = self.client.session
        model = self.session_value("model")
        options = {"session": sid}
        if sid is None:
            options.update(model=model, stt_service=getattr(self.client, "stt_service", None))
        write = self.dictation_writer()
        capture = Dictation(self.connection)
        self.dictation_state = capture

        def started():
            if self.dictation_state is capture:
                self.notify("Dictating… run /dictate again to stop.")

        def preview(text):
            if self.dictation_state is capture and not capture.stopped.is_set():
                write(text)

        def record():
            return capture.record(
                options, lambda: self.run_on_screen(started),
                lambda text: self.run_on_screen(preview, text),
            )

        def failed(error):
            if self.dictation_state is capture:
                self.dictation_state = None
            if isinstance(error, ProtocolError) and error.draft:
                write(error.draft)
            self.failed(error)

        def finished(reply):
            pending = None
            if self.dictation_state is capture:
                self.dictation_state = None
                pending = capture.submission
            if not reply or capture.cancelled.is_set():
                return
            field = self.view.query_one("#message", MessageBox)
            unchanged = pending and pending[:2] == (field.value, self.staged_attachments)
            write(reply.get("draft") or reply.get("text") or "")
            if pending:
                if unchanged and reply.get("text", "").strip() and not reply.get("draft"):
                    self.send(field.value, pending[2], composer=field)
                else:
                    self.notify("Check the draft, then send again.")

        self.request(record, then=finished, failed=failed, lane="dictation")

    def handle_speak(self, rest):
        """Speak the session's latest assistant reply or explicit text."""
        self.auto_speak.interrupt()
        text = (rest or "").strip() or None
        sid = self.client.session
        if sid is None and not text:
            self.note("Use /speak TEXT or send a message first.")
            return
        model = self.session_value("model")

        def work():
            reply = self.connection.synthesize_speech(
                session=sid if text is None else None,
                text=text,
                model=model if sid is None else None,
            )
            media_type = reply.get("media_type", "audio/wav")
            suffix = ".wav" if "wav" in media_type else ".mp3"
            if reply.get("audio_base64"):
                raw = base64.b64decode(reply["audio_base64"])
            elif reply.get("attachment_id"):
                raw = self.connection.read_attachment(
                    reply["attachment_id"], session=sid,
                )
            else:
                raw = b""
            player = audio.play_audio_bytes(raw, suffix=suffix) if raw else None
            return reply, player

        def done(result):
            reply, player = result
            if player:
                self.notify(f"Played via {player}.")
            elif reply.get("attachment_id"):
                self.note(
                    f"Speech saved as attachment {reply['attachment_id']} "
                    "(no local audio player found)."
                )
            else:
                self.note(
                    f"Synthesized {reply.get('size_bytes', 0):,} bytes "
                    "(no local audio player found)."
                )

        self.request(work, then=done, failed=self.failed, lane="upload")

    def rewind_to(self, sid, seq):
        """Rewind, then show the branch it leaves, the message in the input."""

        def rewound(reply):
            self.open(
                sid, remember=False,
                restore_attachments=reply.get("attachments") or None,
                restore_text=reply["text"],
            )

        self.request(lambda: self.connection.rewind(sid, seq), then=rewound)

    def fork_from(self, sid, value):
        """Fork, then open the new session, the message in its input."""

        def forked(reply):
            self.open(
                reply["session"]["id"],
                restore_attachments=reply.get("attachments") or None,
                restore_text=reply["text"],
            )

        seq = None if value == ALL_OF_IT else value
        self.request(lambda: self.connection.fork(sid, seq), then=forked)

    def fill_input(self, text):
        field = self.view.query_one("#message", MessageBox)
        field.value = text
        self.focus_input()

    def session_value(self, name):
        """What the session's next turn runs with for this setting."""
        row = self.row() or {}
        own = getattr(self.client, name)
        if self.client.session is None:
            return own or self.defaults.get(name)
        return row.get(name) or own

    def switch(self, **values):
        """Set what the session runs with: the server keeps it for the next
        turn; a session not made yet is made with it."""
        if values.get("auto_speak") == "off":
            self.auto_speak.interrupt()
        sid = self.client.session
        try:
            if sid is None:
                model = values.get("model")
                if (model and model != self.session_value("model")
                        and "thinking_effort" not in values):
                    self.switch_draft_model(model, values)
                else:
                    self.switch_draft(self.client, values)
            else:
                self.request(lambda: self.connection.set(sid, **values),
                             then=lambda reply: self.switched(sid, reply))
        except Exception as error:
            self.failed(error)
        self.draw()

    def switch_draft_model(self, model, values):
        client = self.client
        selected = client.thinking_effort

        def check():
            effort = selected
            if effort is None:
                listed, _ = self.connection.settings()
                effort = next((row["value"] for row in listed
                               if row["name"] == "thinking_effort"), "default")
            capability = self.connection.features(model, tools=True)
            return effort if render.effort_support(capability, effort) is False else None

        def apply(reset):
            feedback = ""
            if reset is not None and client.thinking_effort == selected:
                values["thinking_effort"] = "default"
                feedback = f" Thinking effort reset from {reset} to Default for {model}."
            self.switch_draft(client, values, feedback)

        self.request(check, then=apply)

    def switch_draft(self, client, values, feedback=""):
        if client is not self.client or client.session is not None:
            return
        if "mode" in values:
            values["mode"] = controller.mode_named(values["mode"], self.modes())
        for name, value in values.items():
            setattr(client, name, value)
        if "workspace" in values:
            self.refresh_skill_completions()
            self.offer_commands()
        said = controller.switched_text(values)
        self.notify(f"This session will start with {said[:1].lower()}{said[1:]}.{feedback}")
        self.draw()

    def switched(self, sid, reply):
        said = controller.switched_text(reply["set"])
        when = "from the next turn" if reply["next_turn"] else "from now"
        feedback = " ".join(reply.get("feedback") or ())
        self.notify(f"{said}, {when}." + (f" {feedback}" if feedback else ""))
        if sid == self.client.session and "workspace" in reply["set"]:
            self.client.workspace = reply["set"]["workspace"]
            self.skill_request = None
            self.refresh_skill_completions()
            if self.screen is self.view:
                self.offer_commands()
        self.lists.resume()
        self.draw()

    def action_cycle_mode(self):
        if self.screen is self.view:
            current = self.session_value("mode")
            mode = controller.next_mode(current, self.mode_rows())
            if mode != current:
                self.switch(mode=mode)

    def on_transcript_at_top(self, message):
        self.load_earlier()

    def load_earlier(self):
        """Earlier records, put in above what shows when a scroll reaches the
        top, which stays on what showed while they come in above it."""
        sid = self.client.session
        if self.oldest is None or self.oldest <= 1:
            return
        if getattr(self, "loading", False):
            return
        self.loading = True
        oldest = self.oldest

        def failed(error):
            self.loading = False
            self.failed(error)

        self.request(lambda: self.connection.history(
            sid, after=0, limit=MAX_RECORDS_SHOWN, before=oldest
        ), then=lambda found: self.earlier(sid, *found), failed=failed)

    def earlier(self, sid, records, gap):
        """Earlier records, fetched (load_earlier), put in above."""
        if sid != self.client.session:
            self.loading = False
            return
        transcript = self.transcript
        made = []
        for record in records:
            made += transcript.blocks(record, self.connection.source)
        head = earlier_line(gap) if gap else "── the start ──"
        # The old line of earlier records goes; the new one leads
        for widget in list(transcript.children)[:1]:
            if widget.has_class("earlier"):
                widget.remove()
        made.insert(0, Plain(head, classes=EARLIER_CLASSES if gap else "note"))
        below = transcript.max_scroll_y - transcript.scroll_y
        transcript.mount(*made, before=0)
        if records:
            self.oldest = records[0]["seq"]

        def settle():
            # The same distance from the end as before: the same view
            transcript.following = False
            transcript.held = max(0, transcript.max_scroll_y - below)
            transcript.scroll_to(y=transcript.held, animate=False,
                                 immediate=True, release_anchor=False)
            self.loading = False

        transcript.call_after_refresh(settle)

    def confirm_delete(self, sid, after=None):
        row = self.row(sid) or {"title": sid}

        def delete(text):
            if (text or "").strip().lower() not in ("y", "yes"):
                return
            self.request(lambda: self.connection.delete(sid), then=deleted)

        def deleted(where):
            self.notify(f"Moved “{row['title']}” to {where}.")
            if sid == self.client.session:
                self.new_session(self.cwd)
            if after is not None:
                after()

        self.ask_line(f"Move “{row['title']}” to the trash? y or n", "", delete)

    def ask_line(self, label, text, done):
        def answered(value):
            if value is None:
                return
            try:
                done(value)
            except ERRORS as error:
                self.notify(str(error), severity="error")

        self.push_screen(PromptView(label, text), answered)

    def notify(self, message, *, markup=True, **options):
        # Never markup, whoever asks: a notice may name a title or a command
        super().notify(message, markup=False, **options)

    # Settings

    def modes(self):
        """The modes the server offers (its `hello`): the client knows none."""
        return [row["name"] for row in self.mode_rows()]

    def mode_rows(self):
        """The server's modes as its hello gives them (row.mode)."""
        return [row for row in self.defaults.get("modes") or ()
                if isinstance(row, dict)]

    def network_rows(self):
        """The server's network choices as its hello gives them."""
        return self.defaults.get("networks") or ()

    def pick_permission(self, name, title, chosen, current=None):
        rows, show = ((self.mode_rows(), controller.mode_line) if name == "mode"
                      else (self.network_rows(), controller.network_line))
        values = [row["name"] for row in rows]
        lines = [show(row) for row in rows]
        selected = lines[values.index(current)] if current in values else None
        self.push_screen(ChoiceView(title, lines, selected, values=values), chosen)

    def model_lists(self):
        """One directory snapshot for both the shortlist and full model search."""
        try:
            reply = self.connection.models(cached=True)
        except ERRORS:
            return [], []
        return controller.served_models(reply), controller.served_models(reply, all_models=True)

    def default_model(self):
        """The server's own model, where config.toml names none."""
        return self.defaults.get("default_model")

    def runs_with(self):
        """What the session in view runs with from its next turn: the server's
        word for a made one; for one not made yet, what it will be made with
        where the user chose it (the rest is the defaults')."""
        if self.client.session is not None:
            return self.connection.runs_with(self.client.session)
        chosen = {
            "mode": self.session_value("mode"),
            "network": self.session_value("network"),
            "model": (self.client.model or self.defaults.get("model")
                      or self.default_model()),
        }
        return {name: value for name, value in chosen.items() if value} | self.client.draft_settings()

    def first_key(self, id):
        """The first of an action's keys, as the views' hints name it."""
        return keybindings.pretty(self.keys[id][0])

    def apply_settings(self):
        """The theme and the keys as config.toml has them, at once."""
        for theme in THEMES.values():
            self.register_theme(theme)
        self.theme = theme_for(self.config["theme"])
        self.keys = keybindings.current_keys(self.config["keys"])
        self.set_keymap(keybindings.keymap(self.config["keys"]))
        if self.view.is_mounted:
            field = self.view.query_one("#message", MessageBox)
            field.placeholder = placeholder(self.keys)

    def save_settings(self, *, then=None, **changes):
        """Apply an edit only after its atomic save, even if the panel closed."""
        owner = self.screen

        def saved(values):
            self.config = values
            self.apply_settings()
            self.draw()
            if then and owner in self.screen_stack and owner.is_attached:
                then()

        def failed(error):
            if isinstance(error, home_lock.HomeLockBusy):
                self.notify("Home is busy. Settings unchanged. Try again shortly.", severity="warning")
            else:
                self.notify(f"Settings unchanged. {error}", severity="error")

        previous_keys = self.config["keys"]
        self.request(
            lambda: config.save(changes, previous_keys=previous_keys, wait_seconds=0),
            then=saved, failed=failed,
        )

    def set_setting(self, name, value, then=None):
        """Change one of ZERO's settings through the server, which reads it for
        its next session; `then()` once it has."""

        def done(_):
            # What a session not made yet starts with
            if name in ("mode", "network", "queue_messages"):
                self.defaults[name] = value
            if name == "model":
                self.defaults["model"] = value or self.default_model()
            # The status line shows a new session's mode and model
            self.draw()
            if then is not None:
                then()

        self.request(lambda: self.connection.set_setting(name, value), then=done)

    def check_action(self, action, parameters):
        # While a new key is captured, every key goes to the capture
        return not isinstance(self.screen, KeyCaptureView)

    # Moving between sessions

    def action_sessions(self):
        if isinstance(self.screen, SessionListView):
            self.screen.action_archived()
            return
        self.push_screen(SessionListView(self))

    def action_next_needing_you(self):
        rows = session_list.needs_you(self.lists.sessions, self.client.session)
        if not rows:
            self.notify("Nothing else needs you.")
            return
        self.leave_views()
        try:
            self.open(rows[0]["id"])
        except ERRORS as error:
            self.note(f"ZERO: {error}")

    def action_previous_session(self):
        self.leave_views()
        while self.back:
            sid = self.back.pop()
            if sid != self.client.session:
                try:
                    self.open(sid, remember=False)
                except ERRORS as error:
                    self.note(f"ZERO: {error}")
                return
        self.notify("No session before this one.")

    def leave_views(self):
        while self.screen is not self.view:
            self.pop_screen()

    def action_interrupt(self):
        """Copy a selection, the input's or the screen's; else stop the moving
        turn, clear the input, or, twice on an empty input, leave."""
        focused = self.focused
        if isinstance(focused, TextArea) and focused.selected_text:
            self.copy(focused.selected_text)
            return
        selected = self.screen.get_selected_text()
        if selected:
            self.copy(selected)
            self.screen.clear_selection()
            return
        if self.screen is not self.view:
            self.pop_screen()
            return
        field = self.view.query_one("#message", MessageBox)
        if self.auto_speak.progress:
            self.auto_speak.interrupt()
            self.draw()
            return
        empty = not field.value
        client = self.client
        stopping = False

        def stop(sid):
            nonlocal stopping
            stopping = True
            self.request(lambda: self.connection.stop(sid),
                         then=lambda receipt: self.stopped(client, receipt),
                         lane="urgent")

        if client.is_python_run and client.ask is not None:
            stop(client.session)
            return
        if client.ctrl_c(empty, stop=stop):
            self.action_leave()
        if not stopping:
            field.value = ""
        if self.client.notice:
            self.notify(self.client.notice)
            self.client.notice = None

    def copy(self, text):
        """Put `text` on the desktop's clipboard and say where it went."""
        took = clipboard.copy(text, osc52=self.copy_to_clipboard)
        size = f"{len(text):,} character{'s' if len(text) != 1 else ''}"
        self.notify(f"Copied {size} (through {took}).", timeout=2)

    # Drawing

    def box_showing(self):
        ask = self.client.ask
        if ask is None:
            return False
        identifier = render.entries.ask_id(ask)
        if self.boxed != identifier and self.client.box_open(self.last_key):
            self.view.query_one("#reply", MessageBox).value = ""
            self.boxed = identifier
            self.picked = 0
        return self.boxed == identifier

    def focus_input(self):
        target = "#reply" if self.box_showing() else "#message"
        if self.screen is self.view:
            self.view.query_one(target, MessageBox).focus()

    def draw(self):
        view = self.view
        # Textual's shutdown stops the app running before it takes the views'
        # parts down, and the draw timer can fire in between
        if not view.is_mounted or not self.is_running:
            return
        row = self.row()
        if self.client.session is None:
            where = session_list.tilde_path(self.client.workspace or self.cwd)
            title = f"new session · {where}"
        elif self.client.is_python_run:
            title = "Python run · " + (session_list.session_title(row) if row else self.client.session)
        else:
            title = (f"{session_list.agent_kind(row or {})} · "
                     f"{(row or {}).get('title', self.client.session)} · "
                     f"{session_list.tilde_path((row or {}).get('workspace') or self.cwd)}")
            badges = session_list.via_badges(row) if row else []
            if badges:
                title += " · " + " · ".join(badges)
        if row and row.get("archived"):
            title = "Archived · " + title
        view.query_one("#title", Static).update(title)
        transcript = self.transcript
        if transcript.max_scroll_y - transcript.scroll_y <= 1:
            transcript.unread = 0
        status = controller.state_text(self.client, row)
        if self.client.is_python_run and row and not self.client.ask:
            status = (row.get("workscheme") or {}).get("status") or status
        view.navigation(status, not transcript.children and not self.client.ask
                        and not self.client.running and not self.opening)
        more = view.query_one("#more", Static)
        more.display = transcript.unread > 0
        more.update(f"↓ {transcript.unread} new below · PgDn")
        line = attention_line(self.lists.sessions, self.client.session, view.conversation_width - 4,
                              self.first_key("next_needing_you"))
        attention = view.query_one("#attention", Static)
        attention.display = bool(line) and not self.client.ask and not view.offered
        if line:
            accent = "$warning" if line.startswith("?") else "$accent"
            attention.update(Content.assemble((line[0], accent), line[1:]))
        else:
            attention.update("")
        box = view.query_one("#askbox")
        showing = self.box_showing()
        was = box.display
        box.display = showing
        view.query_one("#reply").display = showing
        field = view.query_one("#message", MessageBox)
        field.display = not showing
        hint = ("Commands · /agents to open a conversation" if self.client.is_python_run
                else placeholder(self.keys, view.conversation_width))
        if field.placeholder != hint:
            field.placeholder = hint
        chips = view.query_one("#attachments", Static)
        chips.display = bool(self.staged_attachments) and not showing
        if self.staged_attachments:
            parts = [
                f"{item.get('name', 'file')} "
                f"({render.format_bytes(item.get('size_bytes', 0))})"
                for item in self.staged_attachments
            ]
            chips.update("📎 " + " · ".join(parts) + "  · /attach clear")
        if showing:
            view.offer([])
            kind = render.entries.field(self.client.ask, "kind")
            reply = view.query_one("#reply", MessageBox)
            reply.read_only = kind in ("secret", "sign_in")
            reply.placeholder = "" if kind == "sign_in" else "your answer"
            if kind == "sign_in" and reply.value:
                reply.value = ""
            if kind == "secret":
                identifier = render.entries.ask_id(self.client.ask)
                if getattr(self, "private_input_shown", None) != identifier:
                    self.private_input_shown = identifier
                    self.call_after_refresh(self.credential_input)
        decision = view.query_one("#decision", Static)
        decision.display = showing and box.max_scroll_y > 0
        if showing:
            box.query_one(".head", Static).update(self.ask_text())
            if not was:
                box.scroll_home(animate=False)
            if decision.display:
                choices = controller.choices(self.client.ask)
                selected = choices[self.picked][1] if self.picked < len(choices) else "Reply"
                decision.update(Content.assemble(("PgUp/Dn review   ↑↓ choose   Enter ", "$text-muted"),
                                                 (selected, "bold $warning")))
        if showing != was:
            self.focus_input()
        doing = self.auto_speak.progress or controller.progress(self.client, row)
        progress = view.query_one("#progress", Static)
        progress.display = bool(doing) and not showing
        if doing:
            frame = SPINNER[int(time.monotonic() * 4) % len(SPINNER)]
            width = max(10, view.conversation_width - 6)
            progress.update(f"{frame} {controller.fit(doing, width)}")
        view.show_status(controller.status_pieces(self.client, row, self.defaults,
                                                  older=self.older(), split_header=True))

    def ask_text(self):
        ask = self.client.ask or {}
        fields = render.entries.fields_of(ask)
        kind = fields.get("kind")
        if kind == "secret":
            title = fields.get("about") or "Private information needed"
            return Content(title + ": press Enter for masked fields. "
                           "Escape in a field cancels. Values stay out of chat.")
        if kind == "sign_in":
            parts = [(fields.get("about") or "Private sign-in", "bold")]
            if instructions := fields.get("why"):
                parts.append((f"\n{instructions}", ""))
            parts.append(("\nScreen capture and automated input are paused while you sign in.", "dim"))
            hint = "↑/↓ and Enter, or 1/2"
        else:
            prefix = "Question: " if kind == "question" else "$ "
            parts = [(f"{prefix}{fields.get('command', '')}", "bold")]
            if reason := fields.get("reason"):
                parts.append((f"\n{reason}", "dim"))
            if fields.get("about"):
                parts.append((f"\n{fields['about']}", ""))
            if kind != "question":
                parts += [("\n? ", "bold $text-warning"),
                          (controller.PROCEED, "bold")]
            hint = "↑/↓ and Enter, a number, or type an answer"
        for n, (_, label) in enumerate(controller.choices(ask), 1):
            mark = "›" if n - 1 == self.picked else " "
            style = "bold $text-accent" if n - 1 == self.picked else ""
            parts.append((f"\n{mark} {n}. {label}", style))
        parts.append((f"\n  {hint}", "dim"))
        return Content.assemble(*parts)


def ignored(error):
    """A request whose failure isn't worth a word (a seen mark, say)."""


# The line that says how many earlier records wait above, marked so a later
# load finds it
EARLIER_CLASSES = "note earlier"


def earlier_line(count):
    return f"… {count} earlier records: scroll up for them"


def theme_for(name):
    """The theme for the theme setting: dark and light are ZERO's, auto asks
    the desktop which, any other is one of Textual's by its name."""
    if name in THEMES:
        return THEMES[name].name
    if name == "auto":
        return desktop_theme()
    return name


def desktop_theme(run=subprocess.run):
    try:
        light = terminal.light_theme(run)
    except (OSError, subprocess.TimeoutExpired):
        light = False
    return THEMES["light" if light else "dark"].name


class KeyName:
    """A key name where Textual's sequence table wants a Keys member."""

    def __init__(self, value):
        self.value = value


def konsole_shift_enter():
    """Konsole sends ESC O M for Shift+Enter (the keypad's Enter), which
    Textual reads as Enter; read it as Shift+Enter, a new line. Terminals
    with the kitty protocol report Shift+Enter as itself."""
    from textual._ansi_sequences import ANSI_SEQUENCES_KEYS

    ANSI_SEQUENCES_KEYS["\x1bOM"] = (KeyName("shift+enter"),)


def find(sessions, sid):
    for row in sessions:
        if row["id"] == sid:
            return row
    raise LookupError(f"no session {sid}")


def run_full_screen(connection, cwd, session=None, mode=None, model=None,
                    defaults=None, show_list=False, older=lambda: False, network=None, status_target=None):
    konsole_shift_enter()

    def make(sid, notice):
        first = sid if sid is not None else session
        return ZeroApp(connection, cwd, mode=mode, model=model, defaults=defaults,
                       older=older, session=first,
                       show_list=show_list and notice is None, notice=notice, network=network,
                       status_target=status_target if notice is None else None)

    return reopening(make, paths.Paths().crash_log)


# A view that crashes opens again: the server holds the session, so a
# crash costs a moment, never the work. So many within a minute stop it
MAX_CRASHES = 3
CRASH_SECONDS = 60


def reopening(make, log, now=time.monotonic):
    """Run the view `make(session, notice)` builds until it ends without a
    crash; after one, write its traceback to `log` and open the same session
    again, saying why. Returns the exit code."""
    crashes = []
    sid = notice = None
    while True:
        app = make(sid, notice)
        message = app.run(mouse=app.config.get("mouse") == "on")
        # Textual keeps the exception that ended the app (8.2)
        error = getattr(app, "_exception", None)
        if error is None:
            if message:
                print(message)
            return 0
        what = f"{type(error).__name__}: {error}"
        trace = (f"--- {datetime.now().isoformat(timespec='seconds')}\n"
                 + "".join(traceback.format_exception(error)))
        where = f"in {log}"
        try:
            with home_lock.acquire_app_write_lock(log.parent.parent, wait_seconds=0):
                logs.append(log, trace.encode("utf-8", "backslashreplace"))
        except (home_lock.HomeLockBusy, OSError):
            sys.stderr.write(trace)
            where = "on stderr"
        crashes = [t for t in crashes if now() - t < CRASH_SECONDS] + [now()]
        if len(crashes) >= MAX_CRASHES:
            print(f"ZERO's view crashed {MAX_CRASHES} times within a minute, the last "
                  f"with {what}; the latest traceback is {where}. The sessions go on "
                  "in the server, and the next zero opens them.")
            return 1
        sid = app.client.session or sid
        notice = (f"ZERO: the view crashed ({what}) and opened again; the "
                  f"session went on in the server. The traceback is {where}.")
