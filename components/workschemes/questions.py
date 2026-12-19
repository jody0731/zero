"""Questions on a run's own timeline. A trust decision binds to its launch bytes."""

from datetime import datetime, timezone
from uuid import uuid4

from core import entries


def prompt(key, fields):
    question = fields.get("question")
    if not isinstance(question, str) or not question.strip():
        raise ValueError("A question needs text.")
    labels = fields.get("choices")
    if labels is None:
        labels = {}
    if isinstance(labels, list):
        labels = {str(i): item for i, item in enumerate(labels, 1)}
    if not isinstance(labels, dict) or not all(
        isinstance(item, str) and item.strip() for item in (*labels.keys(), *labels.values())
    ):
        raise ValueError("Choices must be text labels or a mapping of codes to labels.")
    approval = key == "trust"
    ask_id = uuid4().hex
    return entries.make(
        "ask", id=ask_id, origin="system", created_at=datetime.now(timezone.utc).isoformat(),
        fields={
            "ask": ask_id, "work_step": key, "command": question,
            "kind": "workscheme_trust" if approval else "question", "tool": "workscheme",
            "why": "", "reason": fields.get("reason", ""), "about": fields.get("about"),
            "choices": list(labels), "choice_labels": labels, "notes": {"requires_user": approval},
        },
    )


def approval(start):
    labels = {"once": "Run once"}
    if start.get("project_id"):
        labels["trust"] = "Trust this version in this project"
    labels["deny"] = "Decline"
    return {
        "question": f"Run project orchestration {start.get('path')}?",
        "choices": labels,
        "reason": f"SHA-256 {start.get('sha256')}",
        "about": start.get("source"),
    }


def answer(ask, message, actor, digest):
    return entries.make(
        "answer", id=uuid4().hex, origin="user", created_at=datetime.now(timezone.utc).isoformat(),
        links=(entries.Link("answers", ask.id),),
        fields={
            "ask": ask.id, "work_step": ask.get("work_step"), "kind": ask.get("kind"),
            "question_text": ask.get("command"), "text": message.text, "source": message.source,
            "choice": message.choice, "actor": actor.to_dict(), "inbox": message.id,
            "request_digest": digest,
        },
    )


def response(records, key):
    for record in reversed(records):
        entry = record.entry
        if entries.has(entry, "answer") and entry.get("work_step") == key:
            return entry.get("choice") if key == "trust" else entry.get("text")
    return None
