"""Report context growth only during a capped turn."""

from components.context.prompts import PROMPTS
from core import entries, replay
from core.hooks import Hook
from components.usage.spend import (
    context_tokens, reread_weighted_tokens, tokens_text,
    turn_reread_weighted_tokens, turn_weighted_tokens,
)


def noted_marks(records, every):
    """How many marks of `every` tokens the context's last note stood past,
    in the context as it stands: 0 with none since it was last written
    whole (usage/spend.py's `context_tokens` says when that is)."""
    for record in reversed(records):
        entry = record.entry
        if entries.has(entry, "system_prompt") and entry.get("why") == "code":
            continue
        if replay.starts_context(entry):
            break
        if entries.has(entry, "note") and entry.get("kind") == "context_size":
            return entry.get("tokens") // every
    return 0


def turn_so_far(records):
    """The open turn's use as the note says it; "" before its first call."""
    steps = sum(entries.has(r.entry, "assistant_reply") for r in records)
    if not steps:
        return ""
    reread = turn_reread_weighted_tokens(records)
    used = tokens_text(turn_weighted_tokens(records))
    return " " + PROMPTS.text("turn_usage", steps=f"{steps:,}", unit="step" if steps == 1 else "steps",
                              used=used, reread=f"{round(reread):,}")


class SizeNote(Hook):
    """One note each time the context has grown by the mark. `limits`: the
    session's, read at each step."""

    def __init__(self, limits):
        self.limits = limits

    def before_model(self, step):
        every = self.limits["context_note_every_tokens"]
        if not every:
            return None
        session = step.turn.session
        context = session.tool_context
        if not (context.get("active_budget_weighted_tokens") or context.get("active_timeout_seconds")):
            return None
        records = session.log.branch()
        tokens = context_tokens(records)
        if tokens is None or tokens < every:
            return None
        if tokens // every <= noted_marks(records, every):
            return None
        turn = turn_so_far(session.log.unfinished_turn())
        session.write("note", kind="context_size", tokens=tokens, text=PROMPTS.notice(
            "context_size", tokens=f"{tokens:,}", turn=turn,
            step=tokens_text(reread_weighted_tokens(tokens))))
        return None
