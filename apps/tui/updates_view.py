"""Check both tracks and apply the shared engine without dropping the editor."""

from textual.binding import Binding
from textual.containers import Horizontal, VerticalScroll
from textual.content import Content
from textual.widgets import Button

from apps.tui.panels import Panel
from apps.tui.widgets import Plain


def lines(reply, message):
    parts = []
    if message:
        parts.extend([(message, "bold $success"), "\n\n"])
    engine, shell = reply["engine"], reply["shell"]
    for label, track in (("Engine", engine), ("Desktop", shell)):
        parts.extend([(label.ljust(10), "bold"), track.get("current", "Not installed")])
        if track.get("latest"):
            parts.append(("   latest " + track["latest"], "$success" if track["available"] else "$text-muted"))
        parts.append("\n")
    if shell.get("registered") and not shell["launchable"]:
        reason = "cannot launch" if shell["present"] else "moved or removed"
        parts.append((f"\nDesktop {reason}. Reopen or reinstall the app.\n", "$warning"))
    elif shell["available"]:
        parts.append(("\nOpen Settings → Updates in Desktop for the shell update.\n", "$text-muted"))
    if not reply["installed"]:
        parts.append(("\nUpdate checks are available in installed releases.\n", "$text-muted"))
    elif reply.get("check_error"):
        parts.append(("\n" + reply["check_error"], "$text-error"))
    elif reply.get("checking"):
        parts.append(("\nChecking for updates…", "$text-muted"))
    elif reply.get("last_checked_at") and not (engine["available"] or shell["available"]):
        parts.append(("\nUp to date", "$success"))
    if reply.get("changes"):
        parts.append(("\nWhat’s new\n", "bold $accent"))
        for line in reply["changes"].splitlines():
            if line.startswith("## "):
                parts.append((line[3:] + "\n", "bold"))
            else:
                parts.append(line + "\n")
        if reply.get("truncated"):
            parts.append(("More changes in the release changelog.", "$text-muted"))
    return Content.assemble(*parts)


class UpdatesView(Panel):
    BINDINGS = [
        Binding("escape,q", "back", show=False),
        Binding("c", "check", show=False),
        Binding("u", "apply", show=False),
        Binding("a", "automatic", show=False),
    ]

    def __init__(self, zero, *, check=False):
        super().__init__()
        self.zero = zero
        self.check = check
        self.result = None
        self.automatic = None
        self.working = self.applying = False
        self.serial = 0

    def compose(self):
        yield Plain("Updates", classes="view-title")
        with Horizontal(id="update-controls"):
            yield Button("Check for updates", compact=True, id="check", disabled=True)
            yield Button("Update & Restart", compact=True, id="apply", disabled=True)
        yield VerticalScroll(Plain(id="update-summary"))
        yield Plain("Esc back", classes="view-keys")

    def on_resize(self, event):
        super().on_resize(event)
        self.query_one("#check", Button).label = "Check" if event.size.width < 42 else "Check for updates"
        self.query_one("#apply", Button).label = "Restart" if event.size.width < 32 else "Update & Restart"

    def on_mount(self):
        self.zero.update_check += 1
        self.refresh_status(check=self.check and self.zero.defaults.get("updates", False))
        self.query_one(VerticalScroll).focus()

    def start(self, message):
        self.working = True
        self.serial += 1
        for button in self.query(Button):
            button.disabled = True
        self.query_one("#update-summary", Plain).update(message)

    def failed(self, error):
        self.working = self.applying = False
        self.query_one("#update-summary", Plain).update(Content.assemble((str(error), "$text-error")))
        self.query_one("#check", Button).disabled = False
        self.query_one(".view-keys", Plain).update("C check · Esc back")

    def refresh_status(self, *, check=False, message="", retries=3):
        if self.working:
            return
        self.start("Checking for updates…" if check else "Reading installation…")
        serial = self.serial
        connection = self.zero.connection

        def load():
            reply = connection.updates(check=check)
            rows, _ = connection.settings()
            return reply, next((s["value"] for s in rows if s["name"] == "auto_check_updates"), None)

        def loaded(data):
            self.working = False
            reply, auto = data
            self.result = reply
            self.automatic = auto
            available = reply["engine"]["available"]
            self.zero.update_available = available or reply["shell"]["available"]
            self.query_one("#check", Button).disabled = not reply["installed"]
            apply = self.query_one("#apply", Button)
            apply.disabled = not available
            apply.display = available
            self.query_one("#update-summary", Plain).update(lines(reply, message))
            self.query_one(VerticalScroll).scroll_home(animate=False)
            keys = []
            if reply["installed"]:
                keys.append("C check")
                if available:
                    keys.append("U update & restart")
                if auto is not None:
                    keys.append(f"A daily checks {'on' if auto else 'off'}")
            self.query_one(".view-keys", Plain).update(" · ".join([*keys, "Esc back"]))
            if reply.get("checking") and retries:
                self.set_timer(2 ** (4 - retries), lambda: self.refresh_status(message=message, retries=retries - 1)
                               if self.serial == serial and self.is_attached else None)

        self.request(load, then=loaded, failed=self.failed, lane="lookup")

    def action_back(self):
        if not self.applying:
            self.app.pop_screen()

    def action_check(self):
        if not self.query_one("#check", Button).disabled:
            self.refresh_status(check=True)

    def action_automatic(self):
        if self.working or self.automatic is None or not self.result["installed"]:
            return
        connection = self.zero.connection
        enabled = not self.automatic
        self.start("Saving daily checks…")

        def saved(_):
            self.working = False
            self.refresh_status()

        self.request(lambda: connection.set_setting("auto_check_updates", enabled), then=saved, failed=self.failed)

    def action_apply(self):
        if self.query_one("#apply", Button).disabled:
            return
        engine = self.result["engine"]
        connection = self.zero.connection
        self.applying = True
        self.start("Verifying the engine and restarting ZERO…")

        def installed(receipt):
            self.working = self.applying = False
            self.refresh_status(check=True, message=f"Engine {receipt['target_version']} is running.")

        self.request(lambda: connection.update_engine(engine), then=installed, failed=self.failed)

    def on_button_pressed(self, event):
        if event.button.id == "check":
            self.action_check()
        else:
            self.action_apply()
