"""Receive masked input privately and admit only its receipt to the session."""

import json
import threading

import paths
from core import attribution, entries, timeline
from custody import CustodyError, CustodyStore, storage_notice_for
from protocol import messages
from server.runtime import Message
from server.services import Refused, Service
from components.mcp_servers import auth as mcp_auth
from components.model import connect, servers
from components.credentials.hooks import CredentialInput
from components.credentials.store import (
    catalog_for, check_expected, connection_binding, status_for,
)
from components.credentials.tool import CANCELLED, SAVED, lookup

PARKED_FIELDS = {
    "action", "labels", "ref_id", "target", "canonical_endpoint_url",
    "expected_revision", "expected_slot_id", "allowed_parts",
}


class CredentialsService(Service):
    name = "credentials"
    private_ask_kinds = {"secret": "This input uses the masked form for credentials."}
    # The durable receipt is indexed by ask id, independent of the wire request id.
    volatile_replies = ("credentials/answer",)
    principal_messages = ("credentials/answer",)

    def __init__(self, make_store=CustodyStore):
        self.make_store = make_store
        self.input_lock = threading.Lock()

    def attach(self, runtime):
        super().attach(runtime)
        self.store = self.make_store(runtime.paths.custody)
        self.catalog = catalog_for(self.store, delete_entry=self._delete_entry)

    def _delete_entry(self, ref_id, *, validate=None):
        return self.store.delete(ref_id, validate=validate)

    def messages(self):
        return {"credentials/answer": self.answer, "credentials/status": self.status,
                "credentials/list": self.list_credentials}

    def status(self, request):
        try:
            return {"ok": True, **status_for(self.store)}
        except CustodyError as error:
            raise Refused(str(error)) from None

    def list_credentials(self, request):
        try:
            return {"ok": True, **lookup(
                self.catalog, request.get("query", ""), request.get("owner", ""),
                request.get("offset", 0), request.get("limit", 50),
            )}
        except CustodyError as error:
            raise Refused(str(error)) from None

    def session_built(self, sid, session):
        if session.tool_context.get("offline_tools"):
            return
        session.tool_context.update({
            "credentials": self.catalog,
            "private_input_results": {"yes": SAVED, "no": CANCELLED},
        })
        session.hooks.hooks.insert(0, CredentialInput(self.store, self.changed))

    def changed(self, target, *, owner="model", probe=False, network="on"):
        if owner == "mcp":
            if mcp_service := self.runtime.services.get("mcp_servers"):
                if hasattr(mcp_service, "credentials_changed"):
                    mcp_service.credentials_changed(
                        target, probe=probe, network=network,
                    )
                elif mcp_service.door is not None:
                    mcp_service.door.credentials_changed(target)
            return
        if models := self.runtime.services.get("models"):
            models.credentials_changed(target)

    def answer(self, request, principal=None):
        with self.input_lock:
            try:
                return self.save_answer(request, principal=principal)
            except (CustodyError, connect.ConnectError, servers.ModelServerError,
                    mcp_auth.McpAuthError) as error:
                raise Refused(str(error)) from None

    def save_answer(self, request, principal=None):
        actor = (
            principal.actor
            if principal is not None
            else attribution.UNKNOWN_CALLER_ACTOR
        )
        if not attribution.is_user_actor(actor):
            raise Refused(
                "Answering a credential prompt requires a human user.",
                code=messages.REQUIRES_USER,
            )
        sid, ask_id = request.get("session"), request.get("ask")
        if not isinstance(sid, str) or not isinstance(ask_id, str):
            raise Refused("A credential answer needs its session and ask ID.")
        source = request.get("source", "user")
        if not isinstance(source, str) or not source:
            raise Refused("A private input receipt needs its sender.")
        message_id = "vault-answer-" + ask_id
        prior = self.runtime.store.query(
            "SELECT payload FROM inbox WHERE id = ? AND session = ?",
            message_id, sid)
        if prior:
            return {"ok": True, "saved": bool(
                json.loads(prior[0]["payload"]).get("private_saved"))}
        state = self.runtime.state(sid)
        with state.lock:
            parked = timeline.parked_ask(self.runtime.read_branch(sid))
            ask = parked.entry if parked is not None else None
            if ask is None or ask.id != ask_id or ask.get("kind") != "secret":
                raise Refused("That private input no longer waits.")
            spec = entries.thaw((ask.get("notes") or {}).get("private_input"))
            if request.get("cancel") is True:
                cancelled = not self.store.has_receipt(ask_id)
            else:
                self._save_values(ask, spec, request.get("values"))
                cancelled = False
        if not cancelled and isinstance(spec, dict) and "target" in spec:
            owner = (spec.get("labels") or {}).get("owner", "model")
            info = self.runtime.store.session(sid)
            session_network = (info or {}).get("network") or "on"
            self.changed(
                spec["target"], owner=owner, probe=True, network=session_network,
            )
        status = "Credential input cancelled." if cancelled else "Credential saved."
        self.runtime.admit(Message(
            id=message_id, text=status, source=source,
            session=sid, reply_to=ask_id,
        ), extra={"reply_kind": "secret", "private_saved": not cancelled},
           principal=principal)
        return {"ok": True, "saved": not cancelled}

    def _save_values(self, ask, spec, values):
        if not isinstance(spec, dict) or not PARKED_FIELDS <= spec.keys():
            raise Refused("Cancel this private input and ask ZERO to reopen it.")
        labels = spec["labels"]
        guard = (
            paths.changing(paths.mcp_servers_file())
            if labels.get("owner") == "mcp"
            else connect.changing_models()
        )
        with guard, self.store.changing() as change:
            if change.receipt(ask.id) is not None:
                return
            owner, target, url = connection_binding(labels)
            expected = (labels["ref_id"], target, url, labels["parts"])
            if expected != (spec["ref_id"], spec["target"], spec["canonical_endpoint_url"],
                            spec["allowed_parts"]):
                raise Refused("The credential recipient changed. Open a new request.")
            previous = change.check(spec["action"], labels)
            check_expected(previous, spec)
            backend = change.prepare()
            if ask.get("storage_notice") != storage_notice_for(backend):
                raise Refused("The credential storage changed. Open a new request.")
            if owner == "model":
                if not isinstance(values, dict) or values.keys() != {"api_key"}:
                    raise Refused("Supply the API key in the masked field.")
                connect.check_api_key(values["api_key"])
                change.save(spec["action"], labels, values, ask_id=ask.id)
            else:
                allowed_parts = set(spec["allowed_parts"])
                if not isinstance(values, dict) or set(values.keys()) != allowed_parts:
                    raise Refused("Supply each requested secret in the masked fields.")
                for value in values.values():
                    mcp_auth.check_secret_value(value)
                if (previous is not None and previous.get("slot_id")
                        and previous.get("url") == url):
                    existing = dict(change.slots[previous["slot_id"]])
                    merged_values = {**existing, **values}
                    merged_labels = {**labels, "url": url, "parts": sorted(merged_values)}
                    change.save(spec["action"], merged_labels, merged_values, ask_id=ask.id)
                else:
                    bound_labels = {**labels, "url": url}
                    change.save(spec["action"], bound_labels, values, ask_id=ask.id)

    def reply(self, sid, ask, payload, *, model, registration_id=None):
        if ask.entry.get("kind") == "secret":
            return ("yes" if payload.get("private_saved") else "no"), None
