"""Session usage for the apps and shared terminal `turn_end` receipts."""

from components.usage.spend import (
    branch_turn_usage_receipt,
    dollars_text,
    log_use,
    tokens_text,
)
from server.services import Service


class UsageService(Service):
    name = "session_usage"

    def turn_end_fields(self, sid, turn_records, end_fields, *, info=None, settings=None):
        """Populate `usage` from in-memory turn records when not already set on `end_fields`."""
        if "usage" in end_fields:
            return None
        elapsed = end_fields.get("seconds")
        usage = branch_turn_usage_receipt(
            turn_records, elapsed_seconds=elapsed, settings=settings,
        )
        return {"usage": usage}

    def session_usage(self, sid):
        log = self.runtime.read_log(sid)
        use = log_use(log.path)
        return {
            "weighted_tokens": use.weighted_tokens,
            "dollars": use.dollars,
            "summary": f"{tokens_text(use.weighted_tokens)} · {dollars_text(use.dollars)}",
            "elapsed_seconds": round(use.seconds, 1),
        }
