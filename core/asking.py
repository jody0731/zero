"""The ask: a call that waits for the user's answer, and what the model
reads of that answer.

The contract between the hooks that want an answer (the rules and the caps
mark a call's notes), the approvers that put the question (permissions/)
and the loop, which parks a turn on the ask and resumes it on
the reply (core/loop.py). Kept apart from all three, so no hook imports
another and the loop holds no approver's words.
"""

import time

# Who a call that needs an approver goes to, as each tool tells the model:
# the mode line (permissions/modes.py) names them, readOnly's no one. "It is
# asked about first" read as the user being asked, in every mode
TO_APPROVER = "the session's approver, whom the environment's mode line names"
DECLINED = "Declined: the user said no to this command."
# The user's "No" at the box: the call isn't run and the turn ends
DECLINED_STOP = (
    "Declined: the user said no to this command, and the turn ended there."
)
APPROVED = "(The user approved this.)"
APPROVED_LATE = "(The user approved this {waited} after you asked.)"
CANCELLED = (
    "Not run: the user replied with a message instead of approving; called "
    "again, it is asked about again."
)
NOT_ASKED = (
    "Not run: the turn was waiting for the user's answer about an earlier call, "
    "and they replied with a message instead."
)


# A tool grant answers the call's own ask. Caps require separate approval.
# What the user may answer at the box: "session", "project", and "saved" only
# when the call's ask has a grant to offer (permissions/grants.py)
YES, SESSION, PROJECT, SAVED, NO = "yes", "session", "project", "saved", "no"
CHOICES = (YES, SESSION, PROJECT, SAVED, NO)
# An ask with no grant to offer
PLAIN_CHOICES = (YES, NO)
# The words each answer shows at the ask's box, for the user; {what} is the
# kind of call a grant lets run (its notes' offer_text)
LABELS = {
    YES: "Yes",
    SESSION: "Yes, and don't ask again this session for {what}",
    PROJECT: "Yes, and allow {what} in this project",
    SAVED: "Yes, and don't ask again for {what}, in any session",
    NO: "No",
}
# What a grant's words say where the call names no kind
OFFER_UNNAMED = "this"


def ask_of(call):
    """The call's permission and cap requests, combined into one ask."""
    return waiting_ask(call.notes)


def waiting_ask(notes, granted=True):
    """ask_of() from a call's notes; with granted=False, as if nothing were
    granted."""
    rule = None if granted and notes.get("granted") is not None else notes.get("rule")
    hits = (rule, notes.get("limit"))
    hits = [hit for hit in hits if hit and hit["action"] == "ask"]
    if len(hits) > 1:
        abouts = [h["about"] for h in hits if h.get("about")]
        return {**hits[0], "reason": "; and ".join(h["reason"] for h in hits),
                "about": " ".join(abouts) or None}
    return hits[0] if hits else None


class _Park:
    """Passed as `ask` by a server that parks a turn on disk until the user replies
    (the server): approvers return Park instead of waiting for an answer."""

    def __repr__(self):
        return "PARK"


PARK = _Park()


def choices(notes):
    """The answers an ask offers: grant options only when the call's own ask
    is all that asks and it has one to offer; "project" only when
    `offer_project_id` is set."""
    if notes.get("offer") and not notes.get("limit"):
        if notes.get("offer_project_id"):
            return list(CHOICES)
        return [YES, SESSION, SAVED, NO]
    return [YES, NO]


def choice_labels(choices, offer_text=None):
    """Each of an ask's answers, in its order, with the words its box shows:
    what an app draws, so none keeps its own copy."""
    what = offer_text or OFFER_UNNAMED
    return {choice: LABELS[choice].format(what=what) for choice in choices
            if choice in LABELS}


def as_clause(fact):
    """A crossing's fact as part of another sentence: its first letter small,
    without its full stop."""
    return fact[:1].lower() + fact[1:].rstrip(".")


def put_to_user(call, ask, why):
    """Pass on why, then ask. The wait is the user's time, not the
    agent's (its working time, usage/, leaves it out)."""
    t0 = time.monotonic()
    try:
        return ask(call, why)
    finally:
        call.turn.waiting += time.monotonic() - t0
