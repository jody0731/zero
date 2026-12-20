"""A repeated call isn't run: the model is pointed at the earlier result."""

import time

from core.tools import entry_has_trait
from core.hooks import Deny, Hook


class RepeatGuard(Hook):
    """Suppress duplicate work while the earlier observation is still current.

    Side-by-side tools can share a batch of observations. A serial call
    separates batches because it can change the state an earlier call saw.
    Time, turn boundaries and a fresh approval also allow a repeat.
    """

    def __init__(self, limits):
        self._limits = limits
        self._seen = {}

    def turn_start(self, turn):
        # (tool, normalised arguments) -> the step it first ran at
        self._seen = {}

    def before_tool(self, call):
        # A call someone already approved runs again when made again
        if (entry_has_trait(call.tool_entry, "changing", call.args)
                or call.notes.get("granted") is not None):
            return None
        if call.key not in self._seen:
            return None
        step, when = self._seen[call.key]
        seconds = time.monotonic() - when
        if seconds >= self._limits["repeat_after_seconds"]:
            return None
        lookup = getattr(call, "resolve_grant", None)
        if lookup is not None and (grant := lookup(call)) is not None:
            call.notes["granted"] = grant
            return None
        return Deny(
            f"Not run: the same call ran at step {step}, {seconds:.0f} s ago; its "
            "result is above."
        )

    def after_tool(self, call):
        if not call.ran or call.error or call.notes.get("cancelled"):
            return
        # Even a failed command can leave a changed workspace.
        if not entry_has_trait(call.tool_entry, "side_by_side", call.args):
            self._seen.clear()
        if not entry_has_trait(call.tool_entry, "changing", call.args):
            self._seen[call.key] = (call.step.number, time.monotonic())
