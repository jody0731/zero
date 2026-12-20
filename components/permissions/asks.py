"""The asks that aren't the user's preferences: a call
that crosses what its tool says is asked about first (leaving the sandbox, an
instruction edit: the tool's `crossing`). Who answers is the mode's
approver (approval.py); a grant can answer first (grants.py).

The note they leave is named "rule", as in older logs, so those read the same.
"""

from core.asking import as_clause
from core.hooks import Hook
from components.permissions.approval import crossing_of


class Asks(Hook):
    """Marks a call that crosses what its tool says is asked
    about, for the mode's approver, in the tool's own words.
    `every_mode` limits asks to tools that require approval in all modes."""

    def __init__(self, every_mode=False, *, tool_context=None):
        self.every_mode = every_mode
        self.tool_context = tool_context

    def allows_side_by_side(self, call):
        return crossing_of(call.name, call.args, self.tool_context) is None

    def _context_for(self, call):
        if self.tool_context is None:
            return None
        turn = getattr(call, "turn", None)
        if turn is None:
            return self.tool_context
        unattended = self.tool_context.get("unattended")
        if callable(unattended):
            return {**self.tool_context, "is_turn_unattended": lambda: bool(unattended(turn))}
        return self.tool_context

    def before_tool(self, call):
        context = self._context_for(call)
        crossing = crossing_of(
            call.name, call.args, context, notes=call.notes,
        )
        protected = bool(crossing and crossing.get("every_mode"))
        if self.every_mode:
            if not protected:
                return None
        if crossing is not None:
            reason = as_clause(crossing.get("reason") or crossing["fact"])
            # A tool with no reason argument (an MCP server's) gives no
            # `why`: its fact is the whole reason
            if "why" in crossing:
                why = str(crossing["why"] or "").strip() or "no reason given"
                reason = f"{reason}: {why.rstrip('.')}"
            rule = {
                "rule": crossing["rule"], "action": "ask",
                "reason": reason, "about": crossing["fact"], "crossing": True,
            }
            if crossing.get("require_direct_approval"):
                rule["require_direct_approval"] = True
            if protected:
                rule["every_mode"] = True
            requires_user = protected or crossing.get("requires_user")
        else:
            return None
        if requires_user:
            rule["requires_user"] = True
        call.notes["rule"] = rule
        return None
