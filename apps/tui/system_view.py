"""Doctor and installation details for the terminal workbench."""

from textual.binding import Binding
from textual.containers import Horizontal, VerticalScroll
from textual.content import Content
from textual.widgets import Button

from apps.tui.panels import Panel
from apps.tui.widgets import Plain


class SystemView(Panel):
    BINDINGS = [
        Binding("escape,q", "app.pop_screen", show=False),
        Binding("c", "copy", show=False),
        Binding("r", "check", show=False),
    ]

    def __init__(self, zero, *, health, focus_area=None):
        super().__init__()
        self.zero = zero
        self.health = health
        self.focus_area = focus_area
        self.diagnostics = None
        self.checking = False

    def compose(self):
        yield Plain("System Health" if self.health else "About ZERO", classes="view-title")
        if self.health:
            with Horizontal(id="doctor-controls"):
                yield Button("Copy Diagnostics", compact=True, id="doctor-copy", disabled=True)
                yield Button("Check again", compact=True, id="doctor-refresh")
        yield VerticalScroll(Plain(id="help"))
        keys = "C copy · R check · " if self.health else ""
        yield Plain(keys + "↑↓ scroll · Esc back", classes="view-keys")

    def on_mount(self):
        self.action_check()
        self.query_one(VerticalScroll).focus()

    def action_check(self):
        if self.checking:
            return
        self.checking = True
        self.diagnostics = None
        content = self.query_one("#help", Plain)
        content.update("Checking this computer…" if self.health else "Reading installation…")
        if self.health:
            self.query_one("#doctor-copy", Button).disabled = True
            self.query_one("#doctor-refresh", Button).disabled = True
        workspace = self.zero.client.workspace
        connection = self.zero.connection

        def finished(text):
            self.checking = False
            content.update(text)
            self.query_one(VerticalScroll).scroll_home(animate=False)
            if self.health:
                self.query_one("#doctor-refresh", Button).disabled = False
                self.query_one("#doctor-copy", Button).disabled = not self.diagnostics

        def checked(reply):
            if self.health:
                self.diagnostics = reply["diagnostics"]
                finished(health_lines(reply["checks"], self.focus_area))
            else:
                finished(about_lines(reply))

        work = (lambda: connection.health(workspace)) if self.health else connection.about
        self.request(work, then=checked, failed=lambda error: finished(str(error)), lane="lookup")

    def action_copy(self):
        if self.diagnostics:
            self.zero.copy(self.diagnostics)

    def on_button_pressed(self, event):
        if event.button.id == "doctor-copy":
            self.action_copy()
        else:
            self.action_check()


def health_lines(checks, focus_area=None):
    parts = [("Copy includes check IDs, results and basic runtime measurements. "
              "Local details stay on this screen.\n", "$text-muted")]
    styles = [("blocked", "Blocked", "$text-error"), ("note", "Notes", "$warning"),
              ("ok", "Passed", "$success")]
    selected = next((row for row in checks if row.get("capability_id") == focus_area), None) if focus_area else None
    if selected:
        styles.sort(key=lambda item: item[0] != selected["status"])
    for status, label, style in styles:
        group = sorted((row for row in checks if row["status"] == status), key=lambda row: row is not selected)
        if group:
            parts.append((f"\n{label} · {len(group)}\n", "bold " + style))
        for check in group:
            parts.extend([("  ● ", style), (check["title"] + "\n", "bold"),
                          ("    " + check["detail"].replace("\n", "\n    ") + "\n", "$text-muted")])
            if check.get("remedy"):
                parts.append("    " + check["remedy"] + "\n")
    return Content.assemble(*parts)


def about_lines(report):
    owners = report["owners"]
    tracks = [label for name, label in (("cli", "Command line"), ("desktop", "Desktop")) if owners[name]]
    installation = "Development checkout" if report["development"] else " · ".join(tracks) or "Standalone"
    return Content.assemble(
        (f"ZERO {report['version']}  ·  {report['build']}\n", "bold $accent"),
        f"{installation}\n\n", ("Engine folder\n", "bold"), f"{report['engine']}\n",
        ("ZERO home\n", "bold"), f"{report['home']}\n\n",
        ("License\n", "bold $accent"), report["license"], ("\nThird-party notices\n", "bold $accent"),
        report["notices"],
    )
