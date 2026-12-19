"""Answer permission requests after the tool's other checks pass."""

from core import tools
from core.asking import DECLINED, PARK, ask_of, put_to_user
from core.hooks import Deny, Park, Hook

REFUSED = "Not run: a rule says to ask first ({reason}), and nobody is here to answer."
READ_ONLY = (
    "Not run: a rule says to ask first ({reason}), and this session's mode, "
    "readOnly, asks nothing."
)
WORKSPACE_ONLY = "Not run: {reason}. This workspace session has no approver."


def ask_user(call, why):
    """Anything but y/yes is a no, end of input included."""
    print(f"  ({why})")
    try:
        answer = input("  Run it? [y/N] ").strip().lower()
    except EOFError:
        answer = ""
    return answer in ("y", "yes")


class Refuse(Hook):
    """A mode without an approver refuses permission requests, so a run gives
    the same answer every time."""

    def __init__(self, text=REFUSED):
        # READ_ONLY in readOnly, where someone may be there but isn't asked
        self.text = text

    def approve(self, call):
        if "question" in call.notes:
            return None
        hit = ask_of(call)
        if hit:
            return Deny(self.text.format(reason=hit["reason"]))


def crossing_of(name, args, context=None, *, notes=None):
    """What the call crosses (its tool's permissions.crossing), or None."""
    meta = tools.metadata_of(name, "permissions") or {}
    check = meta.get("crossing")
    if check is None:
        return None
    if meta.get("crossing_uses_notes"):
        return check(args, context, notes)
    if meta.get("crossing_uses_context"):
        return check(args, context)
    return check(args)


class UserApproval(Hook):
    """Put a permission request to the user."""

    def __init__(self, ask=ask_user):
        self._ask = ask

    def approve(self, call):
        if "question" in call.notes:
            return None
        hit = ask_of(call)
        if not hit:
            return None
        if hit.get("requires_user"):
            call.notes["requires_user"] = True
        if self._ask is PARK:
            return Park(f"rule: {hit['reason']}", hit.get("about"))
        shown = (
            hit["about"]
            if (hit.get("require_direct_approval") and hit.get("about"))
            else hit["reason"]
        )
        answer = put_to_user(call, self._ask, f"rule: {shown}")
        if answer is None:
            return Deny(REFUSED.format(reason=hit["reason"]))
        if not answer:
            return Deny(DECLINED)


class AskApproval(Hook):
    """Ask the user on interactive turns and refuse asks on unattended turns."""

    def __init__(self, ask, unattended):
        self.user = UserApproval(ask) if ask is not None else Refuse()
        self.unattended = unattended

    def approve(self, call):
        if "question" in call.notes or (hit := ask_of(call)) is None:
            return None
        if self.unattended(call.turn):
            return Deny(REFUSED.format(reason=hit["reason"]))
        return self.user.approve(call)
