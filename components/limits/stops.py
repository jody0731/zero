"""End a turn after repeated malformed replies."""

from core.hooks import Hook, Stop


class BrokenReplyLimit(Hook):
    """End the turn after `max_broken_replies` malformed or cut-off replies in
    a row, from the session's `limits` as they stand at each step."""

    def __init__(self, limits):
        self._limits = limits

    def turn_start(self, turn):
        self._streak = 0

    def after_model(self, step):
        self._streak = self._streak + 1 if step.malformed else 0

    def step_end(self, step):
        if self._streak >= self._limits["max_broken_replies"]:
            return Stop(
                "broken_replies",
                f"{self._streak} malformed or cut-off replies in a row"
            )
