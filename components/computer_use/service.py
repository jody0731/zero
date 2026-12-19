"""Serve computer status and admit only outcome receipts for private sign-in."""

import json
import os
import shutil
import threading

from components.attachments.store import valid_session_id
from components.computer_use.browser import Browser, executable
from components.computer_use.controller import ComputerUse
from operating_system import native
from components.computer_use.hooks import PRIVATE_SIGN_IN, SIGN_IN, SIGN_IN_LABELS, reconcile_context
from core import attribution, timeline
from server import rebuild
from server.runtime import Message
from server.services import Refused, Service

RECEIPT_PREFIX = "computer-sign-in-"


def backends():
    desktop = native("desktop")
    capture, inputs = desktop.live_choices(os.environ)
    return {
        "browser": executable(),
        "virtual": list(desktop.virtual_choices()),
        "live_capture": capture or None,
        "live_input": inputs or None,
    }


class ComputerUseService(Service):
    name = "computer_use"
    features = ("computer_use",)
    principal_messages = ("computer/preview", "computer/focus_sign_in")
    private_ask_kinds = {SIGN_IN: PRIVATE_SIGN_IN}

    def __init__(self, *, browser_factory=Browser, desktop_factory=None):
        self.browser_factory = browser_factory
        self.desktop_factory = desktop_factory
        self.backend_lock = threading.Lock()
        self.available = {}

    def inspect_backends(self):
        try:
            found = backends()
        except (ImportError, OSError, RuntimeError):
            # A missing host integration can't interrupt other work.
            found = {}
        with self.backend_lock:
            self.available = found
        return found

    def status_rows(self, view):
        if view.verify:
            self.inspect_backends()
        with self.backend_lock:
            found = self.available
        if not found:
            for name in ("Browser", "Desktop"):
                view.add(name.lower(), name, "Check host access", "advanced", "computer", failed=True)
            return
        browser = found["browser"]
        interactive = bool(found["live_capture"] and found["live_input"])
        virtual = bool(found["virtual"])
        view.add("browser", "Browser", os.path.basename(browser) if browser else "Install a browser",
                 "advanced", "computer", live=bool(browser))
        detail = "This screen" if interactive else "Virtual desktop" if virtual else "Check screen access"
        view.add("desktop", "Desktop", detail, "advanced", "computer",
                 live=interactive or virtual)

    def attach(self, runtime):
        super().attach(runtime)
        self.pool = ComputerUse(runtime.paths.state / self.name,
                                browser_factory=self.browser_factory, desktop_factory=self.desktop_factory)

    def _invalidate_contended_sign_in(self, sid, ask):
        runtime = self.runtime
        info = runtime.store.session(sid)
        lock = runtime.session_lock(sid)
        lock.acquire()
        try:
            log = runtime.log(sid, lock)
            pending = log.unfinished_turn()
            parked = timeline.parked_ask(pending, current_turn=True)
            if parked is None or parked.entry.id != ask["id"]:
                return
            rows = runtime.store.query(
                "SELECT * FROM inbox WHERE id = ? AND session = ?", ask["turn"], sid,
            )
            if not rows:
                return
            row = rows[0]
            runtime.repair_end(
                log, pending, row, "declined",
                "Private sign-in was cancelled because another session holds the display.",
                info=info,
            )
            branch = log.branch()
            end = branch[-1]
            services = [service.rebuild for service in runtime.services.values()]
            writes, _ = runtime.turn_runner.prepare_receipts(sid, branch, end, info=info)
            tracked = runtime.turn_runner.is_tracked_terminal(sid, end, writes, info=info)
            runtime.store.rebuild(
                sid, rebuild.kernel_rows(branch), branch, services,
                receipt=end, receipt_writes=writes, record_receipt=tracked,
            )
            runtime.store.finish(row["arrival"], sid, "idle", log.last_seq)
        finally:
            lock.release()

    def begin(self):
        self.inspect_backends()
        barriers = dict(self.pool.persisted_pauses())
        for ask in self.runtime.store.open_asks():
            if ask["kind"] != SIGN_IN:
                continue
            sid = ask["session"]
            surface, url = ask["tool"], None
            barrier = barriers.pop(sid, None)
            if barrier is not None:
                if not self.pool.restore_pause(sid, surface, url, barrier=barrier):
                    self._invalidate_contended_sign_in(sid, ask)
                    self.pool.cleanup_stale_barrier(sid, barrier)
                continue
            try:
                parked = timeline.parked_ask(self.runtime.read_branch(sid))
                if parked is not None and parked.entry.id == ask["id"]:
                    pause = (parked.entry.get("notes") or {}).get("sign_in_pause") or {}
                    surface, url = pause.get("surface", surface), pause.get("url")
            except timeline.UNOPENABLE_LOG_ERRORS:
                pass
            if not self.pool.restore_pause(sid, surface, url):
                self._invalidate_contended_sign_in(sid, ask)
                self.pool.cleanup_stale_barrier(sid, None)
        for sid, barrier in barriers.items():
            self.pool.cleanup_stale_barrier(sid, barrier)

    def shutdown(self):
        self.pool.shutdown()

    def busy_with(self):
        workers, paused = self.pool.status()
        waiting = set(paused)
        return {SIGN_IN: [worker["session"] for worker in workers if worker["session"] in waiting
                          and (worker["virtual"] or worker["visible_sign_in"])]}

    def session_built(self, sid, session):
        context = session.tool_context
        context.update(computer_use=self.pool, computer_session=sid)
        reconcile_context(context)

    def turn_ended(self, sid, outcome, **details):
        if outcome != "waiting" and self.pool.is_paused(sid):
            ask = self.runtime.store.open_ask(sid)
            if ask is None or ask["kind"] != SIGN_IN:
                self.pool.discard_pause(sid)

    def session_deleted(self, sid):
        if valid_session_id(sid):
            self.pool.delete(sid)
            try:
                shutil.rmtree(self.pool.profile(sid))
            except FileNotFoundError:
                pass

    def messages(self):
        return {"computer/status": self.status, "computer/sign_in_done": self.sign_in_done,
                "computer/close": self.close, "computer/preview": self.preview,
                "computer/focus_sign_in": self.focus_sign_in}

    @staticmethod
    def observer(request, principal):
        sid = request.get("session")
        if not attribution.is_user_actor(principal.actor) or not valid_session_id(sid):
            raise Refused("Choose a session in the human workbench.")
        return sid

    def preview(self, request, principal):
        sid = self.observer(request, principal)
        size = request.get("size", 720)
        if type(size) is not int or size not in (720, 1600):
            raise Refused("Choose a 720 or 1600 pixel preview.")
        try:
            frame = self.pool.preview(sid, request.get("surface"), size)
            return {"ok": True, "frame": frame}
        except (OSError, ValueError) as error:
            raise Refused(str(error)) from None

    def focus_sign_in(self, request, principal):
        sid = self.observer(request, principal)
        with self.pool.operation(sid, create=False) as session:
            self.check_ask(sid, request.get("ask"))
            try:
                return {"ok": True, "focused": bool(self.pool.focus_sign_in(sid, session))}
            except (OSError, ValueError):
                return {"ok": True, "focused": False}

    def status(self, request):
        sid = request.get("session")
        if sid is not None and not valid_session_id(sid):
            raise Refused("Computer status needs a valid session id.")
        sessions, paused = self.pool.status(sid)
        found = self.inspect_backends()
        if not found:
            raise Refused("Computer access could not be checked on this host.")
        return {"ok": True, "backends": found, "sessions": sessions, "paused": paused}

    def close(self, request):
        sid = request.get("session")
        surface = request.get("surface", "all")
        if sid is not None and not valid_session_id(sid):
            raise Refused("Computer close needs a valid session id.")
        if surface not in ("browser", "virtual", "all"):
            raise Refused("Choose browser, virtual, or all.")
        return {"ok": True, "closed": self.pool.close(sid, surface)}

    def receipt(self, sid, message_id):
        prior = self.runtime.store.query(
            "SELECT payload FROM inbox WHERE id = ? AND session = ?", message_id, sid,
        )
        if prior:
            payload = json.loads(prior[0]["payload"])
            if payload.get("reply_kind") != SIGN_IN:
                raise Refused("That inbox id already belongs to another message.")
            return {"ok": True, "completed": bool(payload["sign_in_completed"])}
        return None

    def check_ask(self, sid, ask_id):
        ask = self.runtime.store.open_ask(sid)
        if ask is None or ask["id"] != ask_id or ask["kind"] != SIGN_IN:
            raise Refused("That private sign-in prompt no longer waits.")

    def sign_in_done(self, request):
        sid, ask_id = request.get("session"), request.get("ask")
        source = request.get("source")
        if not valid_session_id(sid) or not isinstance(ask_id, str) or not ask_id:
            raise Refused("A private sign-in reply needs its session and ask id.")
        if not isinstance(source, str) or not source or not attribution.is_user_source(source):
            raise Refused("A private sign-in reply needs to come from the user.")
        cancelled = request.get("cancel", False)
        if type(cancelled) is not bool:
            raise Refused("The cancel field takes true or false.")
        message_id = RECEIPT_PREFIX + ask_id
        if prior := self.receipt(sid, message_id):
            return prior
        with self.pool.operation(sid, create=False) as session:
            if prior := self.receipt(sid, message_id):
                return prior
            self.check_ask(sid, ask_id)
            self.pool.close_sign_in_window(sid, session, preserve_session=not cancelled)
            choice = "cancel" if cancelled else "done"
            self.runtime.admit(Message(
                id=message_id, text=SIGN_IN_LABELS[choice], source=source, session=sid, reply_to=ask_id,
                choice=choice,
            ), extra={"reply_kind": SIGN_IN, "sign_in_completed": not cancelled})
        return {"ok": True, "completed": not cancelled}

    def reply(self, sid, ask, payload, *, model, registration_id=None):
        if ask.entry.get("kind") == SIGN_IN:
            # Also settles a receipt recovered between inbox commit and dispatch.
            self.pool.clear_pause(sid)
            return ("done" if payload.get("sign_in_completed") else "cancel"), None
        return None
