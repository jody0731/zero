"""The consent check: is the user's reply to an ask a plain yes?

The consent model sees only the question
as the user saw it (the command, and why it was asked) and the user's reply,
never the session's history or any command output, so nothing a command printed
can talk it into a yes. It decides one thing: is the reply an unconditional yes
to running exactly this command, now? Anything else (a no, a question, a
condition, a change, hesitation) is not, and goes to the agent as a message. No
words are matched in code: "y" goes through it too. An error or a timeout is not
a yes. Who calls it: the reply step of a server that parks turns (service.py).
"""

import json
import time

from core import entries
from core.asking import NO, YES
from core.llm import QuotaExhausted, complete, is_quota_exhausted, request_error_text, request_failure

from components.permissions.prompts import PROMPTS

PROMPT = PROMPTS.text("consent")

SCHEMA = {
    "name": "consent",
    "schema": {
        "type": "object",
        "properties": {
            "yes": {"type": "boolean"},
            "choice": {"type": "string", "enum": ["yes", "session", "project", "saved"]},
            "reason": {"type": "string"},
        },
        "required": ["yes", "choice", "reason"],
        "additionalProperties": False,
    },
}


class ConsentError(ValueError):
    """The reply isn't a verdict."""


def parse(content):
    """{yes, reason} from the model's reply, or ConsentError."""
    try:
        data = json.loads(content or "")
    except json.JSONDecodeError as e:
        raise ConsentError(f"not JSON: {content!r:.200}") from e
    if not isinstance(data, dict) or not isinstance(data.get("yes"), bool):
        raise ConsentError(f"no yes or no in {content!r:.200}")
    reason = data.get("reason")
    if not isinstance(reason, str):
        raise ConsentError("no reason given")
    verdict = {"yes": data["yes"], "reason": reason.strip()}
    # Lenient: an API without strict output
    choice = data.get("choice", "yes")
    if choice not in ("yes", "session", "project", "saved"):
        raise ConsentError(f"no such choice: {choice!r}")
    if data["yes"]:
        verdict["choice"] = choice
    return verdict


# The grants an ask can offer beside its yes, as the consent check reads
# them
OFFERS = {
    "session": "yes, and {what} run without asking for the rest of this session",
    "project": "yes, and allow {what} in this project from now on",
    "saved": "yes, and {what} run without asking in every session from now on",
}


def chosen_answer(verdict, ask):
    """What a verdict on the user's words picks of the ask's answers: the
    grant the words ask for, if the ask offers it, else a plain yes; None
    when the words aren't a yes."""
    if verdict.get("yes") is not True:
        return None
    offered = ask.get("choices") or [YES, NO]
    choice = verdict.get("choice")
    return choice if choice in offered and choice != NO else YES


def question(ask):
    """The ask as the user saw it, from its `ask` record: with the grants it
    offers, if any."""
    asked = {"tool": ask["tool"], "command": ask["command"], "why": ask["why"]}
    what = ask.get("notes", {}).get("offer_text")
    offered = [c for c in ask.get("choices", ()) if c in OFFERS]
    if what and offered:
        asked["choices"] = {c: OFFERS[c].format(what=what) for c in offered}
    return asked


class Consent:
    """One model call per reply: JSON at temperature 0. `model`: the model
    it asks, as the model component makes it (its name, its API, its name at
    the server, its silence and client as they stand at each check, and how
    to ask it for JSON)."""

    def __init__(self, model):
        self.model = model.name
        self.served_name = model.served_name
        self.asked = model
        # How to ask the model for JSON, as it honours it
        self.json_request = model.json_request
        # Prompt progress where the model honours it (model/features.py)
        self.progress = model.progress

    def message(self, asked, reply):
        return PROMPTS.text("consent_message", asked=json.dumps(asked, ensure_ascii=False),
                            reply=json.dumps(reply, ensure_ascii=False))

    def decide(self, asked, reply, *, registration_id=None):
        """A dict: yes (True only for a plain yes), reason or error, seconds,
        tokens and the model's thinking when it shows it."""
        t0 = time.monotonic()
        conversation = (
            entries.root("system_prompt", "system", text=PROMPT),
            entries.root("text", "user", text=self.message(asked, reply)),
        )
        tokens = thought = None
        try:
            seconds = self.asked.silence()
            reply = complete(
                self.asked.api,
                self.asked.client_for(seconds, registration_id=registration_id),
                self.served_name,
                conversation, silence=seconds,
                **self.asked.request_options(zero_temperature=True),
                **self.json_request(SCHEMA), **self.progress(),
            )
            tokens = [reply.prompt_tokens, reply.cached_tokens,
                      reply.completion_tokens]
            thought = reply.reasoning
            verdict = parse(reply.content)
            # Only an offered grant counts; any other is a plain yes
            if verdict.get("choice") not in ("yes", *asked.get("choices", {})):
                verdict["choice"] = "yes"
        except QuotaExhausted:
            raise
        except Exception as e:
            client = getattr(self.asked, "client", None)
            if is_quota_exhausted(e):
                server = self.asked.server
                raise QuotaExhausted(request_failure(
                    e, "generate_reply", server.name, title=server.title,
                )) from None
            # An ordinary failure leaves the reply for the agent to read.
            detail = request_error_text(e, client)
            verdict = {"yes": False, "error": detail}
        verdict["seconds"] = round(time.monotonic() - t0, 1)
        verdict["model"] = self.model
        if tokens:
            verdict["tokens"] = tokens
        if thought:
            verdict["thinking"] = thought
        return verdict
