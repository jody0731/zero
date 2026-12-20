"""The permissions' service in the server (server/services.py): the reply step, and the
`grant/list` and `grant/forget` messages.

The reply step runs when a reply reaches a parked ask. One of the ask's
choices picked at the box is the answer; words are read by the consent check
(consent.py), and a plain yes runs the call, with the grant the words ask for
if the ask offers it. A "saved" answer writes its grant to the user's file
(grants.py).
"""

from core import attribution, entries
from core.asking import PROJECT, SAVED, YES
from server.admission import picked
from server.services import Service, Refused
from components.permissions import grants
from components.permissions.consent import chosen_answer, question

# Why a session's grant can't be taken back now
TURN_HOLDS = (
    "a turn is running or waiting for an answer in this session; take it back "
    "once it has ended"
)


class PermissionsService(Service):
    name = "permissions"

    def __init__(self, make_consent, saved_permissions=None):
        """`make_consent(model)` builds the consent check for a session's
        model (the assembly's, which knows the models). `saved_permissions()`:
        the user's file of saved permissions, where a "saved" answer goes;
        None for none (the evals), when it counts for the session."""
        self.make_consent = make_consent
        self.saved_permissions = saved_permissions
        # One consent check per model: model name → Consent
        self.consents = {}

    def messages(self):
        return {"grant/list": self.list_message, "grant/forget": self.forget_message}

    def list_message(self, request):
        sid = request.get("session")
        if not isinstance(sid, str):
            raise Refused("grant/list needs a session string")
        return {"ok": True, "grants": self.grants(sid)}

    def forget_message(self, request):
        sid, grant = request.get("session"), request.get("grant")
        if not isinstance(sid, str):
            raise Refused("grant/forget needs a session string")
        if not isinstance(grant, str):
            raise Refused("grant/forget needs the grant's id, a string")
        return {"ok": True, **self.forget_grant(sid, grant)}

    def reply(self, sid, record, payload, *, model, registration_id=None):
        ask = record.entry.fields
        if ask.get("kind") in self.runtime.private_ask_kinds:
            return None
        addresses_ask = payload.get("reply_to") == record.entry.id
        if ask.get("kind") == "question":
            return picked(record, payload), None
        choice, verdict = picked(record, payload), None
        explicit = ask.get("notes", {}).get("requires_choice")
        if addresses_ask and choice is None and not explicit:
            verdict = self.consent(model, ask, payload["text"], registration_id=registration_id)
            choice = chosen_answer(verdict, ask)
        actor = payload.get("actor")
        is_human = (
            attribution.is_user_actor(actor)
            if actor is not None
            else attribution.is_user_source(payload.get("source"))
        )
        if choice in (PROJECT, SAVED) and not is_human:
            # Non-user callers cannot save persistent project or global grants.
            choice = YES
        elif choice == SAVED:
            path = self.saved_permissions and self.saved_permissions()
            grants.save_grant(path, ask, choice, sid)
        elif choice == PROJECT:
            notes = ask.get("notes") or {}
            offer_project_id = notes.get("offer_project_id")
            offer_grant = notes.get("offer")
            projects = self.runtime.services.get("projects")
            saved_id = None
            if (
                projects is not None
                and offer_project_id
                and offer_grant
            ):
                try:
                    saved_id = projects.save_grant_for_session(
                        sid, offer_project_id, entries.thaw(offer_grant),
                    )
                except (Refused, ValueError):
                    saved_id = None
            if saved_id is None:
                choice = YES
        return choice, verdict

    def consent(self, model, ask, text, *, registration_id=None):
        if model not in self.consents:
            self.consents[model] = self.make_consent(model)
        options = {"registration_id": registration_id} if registration_id is not None else {}
        return self.consents[model].decide(question(ask), text, **options)

    def grants(self, sid):
        """The user's session, project, and saved grants, each with its description."""
        info = self.runtime.store.session(sid)
        if info is None:
            raise Refused(f"no session {sid!r}")
        path = self.saved_permissions and self.saved_permissions()
        projects = self.runtime.services.get("projects")
        project_held = []
        if projects is not None:
            project_id = projects.project_id_for(sid)
            if project_id:
                project_held = projects.project_grants(project_id)
        held = grants.listing(
            self.runtime.read_branch(sid), path, project_grants=project_held,
        )
        return [{**g, "description": grants.describe(g["grant"])} for g in held]

    def forget_grant(self, sid, grant_id):
        """Take a grant back: a saved or project one from disk, a session's
        with a `forget` record (refused while a turn runs or waits)."""
        found = {g["id"]: g for g in self.grants(sid)}.get(grant_id)
        if found is None:
            raise Refused(f"no permission {grant_id!r} in this session")
        if found["scope"] == "saved":
            grants.forget_saved(self.saved_permissions(), grant_id)
            return {"forgot": grant_id}
        if found["scope"] == PROJECT:
            projects = self.runtime.services.get("projects")
            if projects is None or not projects.forget_grant(found["project_id"], grant_id):
                raise Refused(f"no permission {grant_id!r} in this session")
            return {"forgot": grant_id}
        self.runtime.append_between_turns(
            sid, TURN_HOLDS, "forget", grant=grant_id
        )
        return {"forgot": grant_id}
