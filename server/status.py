"""Read-only views of the running engine and its connected clients."""

from contextlib import contextmanager
from itertools import count
from pathlib import Path
import threading

from core import timeline
from operating_system import process_identity
from server.services import Refused
import settings


def phrase(text):
    # A caller's display name is untrusted even on the human's own terminal.
    clean = " ".join("".join(c for c in text if c.isprintable()).split())
    return clean if len(clean) <= 120 else clean[:119] + "…"


SIGNAL = {"live": "● live", "off": "○ off", "fault": "! fault"}
PAGES = {
    "general": "General", "health": "System Health", "advanced": "Advanced",
    "mcp": "Connections", "pairing": "Connections",
}


def terminal_table(report):
    """One plain-text projection for the installed launcher and the Python CLI."""
    lines = []
    for group in ("core", "extensions"):
        lines.append(group.upper())
        for row in report[group]:
            lines.append(f"  {SIGNAL[row['state']]:7}  {row['name']:<19}  "
                         f"{row['detail']}  → {PAGES[row['page']]} [{phrase(row['id'])}]")
        lines.append("")
    lines.append("zero status --open ID    Open the setting for a row.")
    return "\n".join(lines) + "\n"


class Connections:
    """Count paired list streams by lifetime. A stdio caller lives across requests."""

    def __init__(self):
        self.lock = threading.Lock()
        self.pairings = set()
        self.callers = {}
        self.overflow = False
        self.ids = count(1)

    @contextmanager
    def paired(self):
        with self.lock:
            number = next(self.ids)
            self.pairings.add(number)
        try:
            yield
        finally:
            with self.lock:
                self.pairings.discard(number)

    def _prune(self):
        for key, (_, target, _) in list(self.callers.items()):
            try:
                if not target.wait_exited(0):
                    continue
            except OSError:
                pass
            self.callers.pop(key)
            target.close()

    def observe(self, actor, pid):
        if not pid or actor.kind != "caller":
            return
        key = (pid, actor.id)
        with self.lock:
            self._prune()
            if key in self.callers:
                return
            if len(self.callers) >= 128:
                # Without an exit handle for omitted callers, the observation
                # remains incomplete until this connection tracker closes.
                self.overflow = True
                return
            try:
                target = process_identity.pin(pid)
            except OSError:
                return
            self.callers[key] = next(self.ids), target, phrase(actor.label)

    def add_to(self, view):
        with self.lock:
            self._prune()
            for number, _, label in self.callers.values():
                view.add(f"caller-{number}", label, "External caller", "pairing", live=True, group="appended")
            if self.overflow:
                view.add("caller-limit", "Caller list incomplete", "Tracking limit reached (128 callers)",
                         "pairing", failed=True, group="appended")
            for number in sorted(self.pairings):
                view.add(f"pair-{number}", "Workbench", "Paired window", "pairing", live=True, group="appended")

    def close(self):
        with self.lock:
            for _, target, _ in self.callers.values():
                target.close()
            self.callers.clear()
            self.overflow = False


class View:
    """Collect the effective session selection or the defaults at one request."""

    def __init__(self, runtime, request):
        self.verify = request.get("verify", False)
        if not isinstance(self.verify, bool):
            raise Refused("verify must be a boolean")
        self.terminal = request.get("terminal", False)
        if not isinstance(self.terminal, bool):
            raise Refused("terminal must be a boolean")
        self.session = request.get("session")
        draft = request.get("draft", {})
        if not isinstance(draft, dict) or draft.keys() - set(timeline.SWITCHABLE):
            raise Refused("Use session settings for a draft.")
        self.use_default = self.session is None and "model" not in draft
        if self.session is not None:
            if draft:
                raise Refused("Choose a session or a draft.")
            if not isinstance(self.session, str) or not self.session.strip():
                raise Refused("Choose an existing session.")
            self.values = runtime.runs_with(self.session)
        else:
            self.values = dict(runtime.config(), model=runtime.model, mode=runtime.mode, network=runtime.network)
            for name, value in draft.items():
                if not isinstance(value, str) or not value.strip():
                    raise Refused(f"Expected a {name} string.")
                if name == "workspace" and not Path(value).is_absolute():
                    raise Refused("Select an absolute project folder.")
                if name in settings.BY_NAME and (problem := settings.check(name, value)):
                    raise Refused(problem)
                self.values[name] = value
        self.core = []
        self.extensions = []
        self.appended = []

    def add(self, key, name, detail, page, target="", *, live=False, failed=False, group="extensions"):
        rows = {"core": self.core, "extensions": self.extensions, "appended": self.appended}[group]
        rows.append({
            "id": key, "name": phrase(name), "detail": phrase(detail),
            "state": "fault" if failed else "live" if live else "off",
            "page": page, "target": target,
        })

    def report(self, runtime, connections=None):
        for service in runtime.services.values():
            service.status_rows(self)
        if connections is not None:
            connections.add_to(self)
        report = {"ok": True, "core": self.core, "extensions": self.extensions + self.appended,
                  "verified": self.verify}
        if self.terminal:
            return {"ok": True, "terminal": terminal_table(report)}
        return report
