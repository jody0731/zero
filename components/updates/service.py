"""A server verifies requests and stages engines while the current engine is live."""

from pathlib import Path
import threading

from core import attribution
from installation import discovery, install_folder, releases, transaction
from protocol import messages, version
from server.services import Refused, Service


class Updates(Service):
    name = "updates"
    features = ("updates",)
    volatile_replies = principal_messages = ("server/update",)

    def __init__(self):
        self.store = install_folder.installed()
        self.checking = threading.Lock()

    def messages(self):
        return {"server/update": self.update}

    def on_use(self):
        """No timer. An unattended check never holds the server open."""
        if (not self.store or not self.runtime.config().get("auto_check_updates", True)
                or not self.checking.acquire(blocking=False)):
            return

        def background():
            try:
                discovery.check(self.store, automatic=True)
            except (OSError, ValueError, install_folder.InstallError, install_folder.Busy):
                # Manual checks report errors to the requester. A release
                # lookup failure is stored with the time of the attempt.
                pass
            finally:
                self.checking.release()

        try:
            if (self.store.transaction.exists() or not discovery.due(
                    discovery.cached(self.store, self.store.current_version()))):
                self.checking.release()
                return
            threading.Thread(target=background, daemon=True, name="release-check").start()
        except (OSError, ValueError, RuntimeError, install_folder.InstallError):
            self.checking.release()

    def after_start(self):
        self.on_use()

    def session_built(self, sid, session):
        if not session.tool_context.get("preview"):
            self.on_use()

    def update(self, request, principal):
        if (not attribution.is_user_actor(principal.actor)
                or principal.max_mode is not None or principal.max_network is not None):
            raise Refused("Only a user client can manage updates.")
        try:
            return self._request(request)
        except (install_folder.InstallError, install_folder.Busy, releases.ReleaseError,
                ValueError, TypeError, OSError) as error:
            raise Refused(str(error)) from None

    def _request(self, request):
        store = self.store
        action = request.get("action")
        if action not in ("status", "check", "apply"):
            raise Refused("Choose status, check or apply.")
        if action != "status" and not store:
            raise Refused("This is a development checkout. The updater manages installed engines.")
        if store and request.get("installation_id") != store.identity:
            raise Refused("This server belongs to another installation. Stop it and reopen ZERO here.")
        operation = request.get("operation_id")
        home = self.runtime.paths.home
        if operation is not None and (not isinstance(operation, str)
                                      or not transaction.OPERATION.fullmatch(operation)):
            raise Refused("Invalid update operation ID.")
        if action == "check":
            with self.checking:
                discovery.check(store)
        if action == "apply":
            selected = transaction.request(home, operation, request.get("expected_generation"),
                                           request.get("target_version"))
            prior = transaction.match(store, selected)
            if not prior:
                busy = self.runtime.busy_with()
                if busy:
                    reasons = messages.busy_text(busy)
                    raise Refused(f"Finish active work before updating ({reasons}).")
                if not discovery.available(selected["expected_generation"], selected["target_version"]):
                    raise Refused("Select a newer engine to update.")
                record = discovery.cached(store, selected["expected_generation"])
                if not record or record.get("latest") != selected["target_version"]:
                    raise Refused("Check for updates again before installing this version.")
                expected = request.get("digest", record["digest"])
                if expected != record["digest"]:
                    raise Refused("The selected release changed. Check again.")
                for service in self.runtime.services.values():
                    service.check_update(self.runtime.store, self.runtime.read_records)
                prior = transaction.prepare(store, self.runtime.paths, selected, expected)
            result = transaction.summary(prior)
            return dict(ok=True, operation=result, handoff=prior["phase"] in transaction.PHASES)
        if action == "status":
            self.on_use()
        result = discovery.status(store, version.release(), checking=self.checking.locked())
        if store and operation:
            prior = transaction.receipt(store, home, operation) or transaction.pending(store)
            if (prior and prior["operation_id"] == operation
                    and Path(prior["home"]) == home.resolve()):
                result["operation"] = transaction.summary(prior)
        return dict(ok=True, **result)
