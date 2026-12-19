"""Opt-in weighted-token budget, active-turn timeout, and turn usage telemetry."""

import inspect
import threading

from core import entries
from core.hooks import Hook, Stop
from components.usage.spend import turn_usage_receipt


class BudgetLimit(Hook):
    """Enforce opt-in weighted-token budgets and active wall-clock timeouts,
    and populate always-on turn weighted-token telemetry on turn_end."""

    def __init__(self, *, budget_weighted_tokens=None, timeout_seconds=None):
        self._budget_weighted_tokens = budget_weighted_tokens
        self._timeout_seconds = timeout_seconds
        self._lock = threading.Lock()
        self._timer = None
        self._turn_token = 0
        self._timer_token = None
        self._expired_token = None
        self._expired_done = None
        self._active_turn = None
        self._claim_park_fn = None

    def _remaining_timeout_seconds(self):
        """Exact monotonic remaining timeout seconds for the active turn, or None."""
        if self._timeout_seconds is None:
            return None
        with self._lock:
            turn = self._active_turn
        if turn is None:
            return None
        return max(float(self._timeout_seconds) - turn.agent_seconds(), 0.0)

    def _cancel_timer(self):
        with self._lock:
            timer, self._timer = self._timer, None
            self._timer_token = None
        if timer is not None:
            timer.cancel()

    @staticmethod
    def _accepts_control_args(fn):
        try:
            sig = inspect.signature(fn)
        except (TypeError, ValueError):
            return True
        positional = 0
        for param in sig.parameters.values():
            if param.kind == inspect.Parameter.VAR_POSITIONAL:
                return True
            if param.kind in (
                inspect.Parameter.POSITIONAL_ONLY,
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
            ):
                positional += 1
        return positional >= 2

    def _expire_turn(self, turn, *, timer_token=None):
        """Idempotently expire `turn` and stop its descendants once per turn token."""
        detail = f"Turn exceeded timeout ({self._timeout_seconds:g} s)."
        first = False
        timer = None
        with self._lock:
            if timer_token is not None and (
                timer_token != self._turn_token or timer_token != self._timer_token
            ):
                return False
            current_token = self._turn_token
            if self._expired_token == current_token:
                done_event = self._expired_done
            else:
                self._expired_token = current_token
                done_event = threading.Event()
                self._expired_done = done_event
                timer, self._timer = self._timer, None
                self._timer_token = None
                first = True
        if not first:
            if timer_token is None and done_event is not None:
                # Runner thread waits for an in-flight timer expiry so state.running stays
                # bound to this turn until stop_descendants_for_timeout finishes.
                done_event.wait()
            return True
        try:
            if timer is not None:
                timer.cancel()
            stop_subtree = turn.session.tool_context.get("stop_subtree_on_timeout")
            signaled_by_subtree = False
            if callable(stop_subtree) and self._accepts_control_args(stop_subtree):
                try:
                    stop_subtree(turn.control, detail)
                    signaled_by_subtree = True
                except Exception:
                    pass
            if not signaled_by_subtree:
                if turn.control is not None:
                    turn.control.stop_outcome = "timed_out"
                    turn.control.stop_detail = detail
                    turn.control.stop.set()
                if callable(stop_subtree) and not self._accepts_control_args(stop_subtree):
                    try:
                        stop_subtree()
                    except Exception:
                        pass
        finally:
            done_event.set()
        return True

    def _claim_park(self, turn):
        """Atomically order ask parking against active-turn timeout expiry.

        Returns False if timeout expiry already claimed this turn, signaling
        `turn.control` immediately without waiting on `_expired_done` so this
        can safely run under `state.lock`. Returns True if parking won,
        advancing `_turn_token` so any racing timer callback exits as a no-op.
        """
        if self._timeout_seconds is None:
            with self._lock:
                if self._active_turn is turn:
                    self._active_turn = None
            return True
        detail = f"Turn exceeded timeout ({self._timeout_seconds:g} s)."
        timer = None
        expired = False
        with self._lock:
            if self._active_turn is not turn:
                return True
            if self._turn_token > 0 and self._expired_token == self._turn_token:
                expired = True
            else:
                self._turn_token += 1
                timer, self._timer = self._timer, None
                self._timer_token = None
                self._active_turn = None
        if expired:
            if turn.control is not None:
                turn.control.stop_outcome = "timed_out"
                turn.control.stop_detail = detail
                turn.control.stop.set()
            return False
        if timer is not None:
            timer.cancel()
        return True

    def _clear_claim_park_hook(self, turn):
        claim_fn = self._claim_park_fn
        if claim_fn is not None and turn.session.tool_context.get("claim_park_before_timeout") is claim_fn:
            turn.session.tool_context.pop("claim_park_before_timeout", None)
        self._claim_park_fn = None

    def _trigger_timeout(self, turn, token):
        self._expire_turn(turn, timer_token=token)

    def _check_timeout(self, turn):
        if self._timeout_seconds is None:
            return None
        with self._lock:
            already_expired = (
                self._turn_token > 0 and self._expired_token == self._turn_token
            )
        if already_expired or turn.agent_seconds() >= self._timeout_seconds:
            self._expire_turn(turn)
            return Stop("timed_out", f"Turn exceeded timeout ({self._timeout_seconds:g} s).")
        return None

    def _check_budget(self, session):
        use_reader = session.tool_context.get("session_use")
        if use_reader is None:
            return None
        if self._budget_weighted_tokens is not None:
            spent = use_reader.subtree_weighted_tokens()
            if spent >= self._budget_weighted_tokens:
                return Stop(
                    "budget_exceeded",
                    f"Reached weighted-token budget ({round(spent):,} / "
                    f"{self._budget_weighted_tokens:,} weighted tokens).",
                )
        check_ancestor = getattr(use_reader, "ancestor_budget_exceeded", None)
        if callable(check_ancestor):
            reason = check_ancestor()
            if reason:
                return Stop("budget_exceeded", reason)
        return None

    def turn_start(self, turn):
        self._cancel_timer()
        with self._lock:
            self._turn_token += 1
            token = self._turn_token
            self._active_turn = turn
        if self._timeout_seconds is None:
            return

        def _claim_park_for_turn(_turn=turn):
            return self._claim_park(_turn)

        self._claim_park_fn = _claim_park_for_turn
        turn.session.tool_context["claim_park_before_timeout"] = _claim_park_for_turn
        remaining = float(self._timeout_seconds) - turn.agent_seconds()
        if remaining <= 0:
            self._expire_turn(turn)
            return
        timer = threading.Timer(remaining, self._trigger_timeout, args=(turn, token))
        timer.daemon = True
        with self._lock:
            if self._turn_token != token:
                return
            self._timer = timer
            self._timer_token = token
        timer.start()

    def turn_parked(self, turn):
        self._claim_park(turn)
        self._clear_claim_park_hook(turn)

    def before_model(self, step):
        stop = self._check_timeout(step.turn)
        if stop is not None:
            return stop
        return self._check_budget(step.turn.session)

    def step_end(self, step):
        stop = self._check_timeout(step.turn)
        if stop is not None:
            return stop
        return self._check_budget(step.turn.session)

    def turn_end(self, turn):
        self._cancel_timer()
        self._clear_claim_park_hook(turn)
        with self._lock:
            if self._active_turn is turn:
                self._active_turn = None
            done_event = (
                self._expired_done
                if self._turn_token > 0 and self._expired_token == self._turn_token
                else None
            )
        if getattr(turn, "outcome", None) == "timed_out" and done_event is not None:
            # Wait for in-flight descendant reaping before finalizing a timed-out turn.
            done_event.wait()
        log = turn.session.log
        records = (
            log.kept_unfinished_turn()
            if hasattr(log, "kept_unfinished_turn")
            else log.unfinished_turn()
        )
        settings = turn.session.settings or {}
        receipt = turn_usage_receipt(
            records, settings, elapsed_seconds=turn.agent_seconds(),
        )
        turn.weighted_tokens = receipt["weighted_tokens"]
        turn.usage = receipt
