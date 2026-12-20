"""The hook names, which ones decide, and how hooks get called.

A hook is a class whose method names are hook names. At each hook the loop
calls only the hooks that have that method, in profile order.

- watch hooks: every hook is called; what it returns is ignored.
- collect hooks: every hook is called; the texts are joined in profile order.
- decide hooks: every hook is called (no stopping at the first answer), then
  any Deny or Stop wins, so hook order can never turn a denial into permission;
  then a Park, then the longest Retry. Nothing means "no opinion", never
  "allow".
- pipe hooks: each hook in turn may hand back a new value (a tool's result
  as the log keeps it); None keeps the value as it is.

A crash in a decide hook fails closed (Deny or Stop); a crash in a watch,
collect or pipe hook is only a warning, and a pipe goes on with the value it
had. Either way it's kept in `errors` for the log.
"""

import traceback
from dataclasses import dataclass

from core.entries import Entry
from core.llm import model_errors, QuotaExhausted

# compaction_asked: a compaction asked for between turns (the user's), done
# by the hook that keeps the context
WATCH = {"turn_start", "after_model", "after_tool", "turn_parked", "turn_end",
         "compaction_asked"}
# switched: what a session runs with after the user changed it between
# turns, told to the model in a note; resumed: what the restart note adds,
# when a turn cut off by a stopped server goes on; interrupted: what the
# note of a turn the user interrupted adds (the jobs still running);
# rewound: what the note of a rewind adds of the part it leaves behind (the
# files written there, the jobs started there that still run)
COLLECT = {"system_prompt", "switched", "resumed", "interrupted", "rewound"}
COLLECT_ITEMS = {"compaction_carry_candidates", "deferred_sources"}
COLLECT_ENTRIES = {"compaction_carry", "turn_input_entries"}
DECIDE = {"before_model", "before_model_request", "model_error", "before_tool",
          "approve", "step_end"}
# tool_result: a call's result before it is logged; notice: a notice's text
# (a job's end) before it is logged (the context component saves one past
# its share to a file); assistant_entry: a model reply's entry before it is
# logged (e.g. materializing hosted media outputs into session attachments)
PIPE = {"tool_result", "notice", "assistant_entry"}
# allows_side_by_side: veto parallel execution of a side_by_side tool call
VETO = {"allows_side_by_side"}
EVENTS = WATCH | COLLECT | COLLECT_ITEMS | COLLECT_ENTRIES | DECIDE | PIPE | VETO


@dataclass(frozen=True, slots=True)
class CarryCandidate:
    name: str
    description: str


class Hook:
    """Base class. Subclasses add methods named after hooks, nothing else."""

    def __repr__(self):
        return type(self).__name__


class Deny:
    """Don't run this tool call; the model gets `reason` as the result."""

    def __init__(self, reason):
        self.reason = reason


class Stop:
    """End the turn with this outcome."""

    def __init__(self, outcome, detail):
        self.outcome = outcome
        self.detail = detail


class Park:
    """Don't run this tool call yet: the turn waits on disk for the user's reply
   . `why` is what the user is shown; `about`, what the ask is about, a
    statement; `reason` can override the one in the call."""

    def __init__(self, why, about=None, reason=None):
        self.why = why
        self.about = about
        self.reason = reason


class Question(Park):
    """A question's answer is data, never permission to execute a call."""

    def __init__(self, text, labels, kind="question", *, storage_notice=None):
        super().__init__(text)
        self.labels = labels
        self.kind = kind
        self.storage_notice = storage_notice


class ModelAsk(Park):
    """A durable ask before a model call, without a fabricated tool call."""

    def __init__(self, why, command, notes, about=None):
        super().__init__(why, about)
        self.command = command
        self.notes = notes


class Retry:
    """Retry the failed model call after `delay` seconds."""

    def __init__(self, delay):
        self.delay = delay


class HookRunner:
    def __init__(self, hooks):
        self.hooks = list(hooks)
        # Hook crashes since the loop last took them: (where, traceback)
        self.errors = []
        # A typo like `before_tools` would otherwise be silently never called,
        # so public methods must be hook names; helpers start with _
        for hook in self.hooks:
            public = [n for n in dir(type(hook)) if not n.startswith("_")]
            unknown = [n for n in public if n not in EVENTS]
            if unknown:
                raise TypeError(f"{hook!r}: not hook names: {unknown}")

    def take_errors(self):
        errors, self.errors = self.errors, []
        return errors

    def _each(self, name, *args):
        """Yield (hook, answer, crash) for every hook that joins this hook."""
        for hook in self.hooks:
            method = getattr(hook, name, None)
            if method is None:
                continue
            try:
                yield hook, method(*args), None
            except QuotaExhausted:
                raise
            except Exception as e:
                if name == "before_model_request" and isinstance(e, model_errors()):
                    raise
                where = f"{hook!r}.{name}"
                self.errors.append({"where": where, "error": traceback.format_exc()})
                print(f"(warning: {where} crashed: {type(e).__name__}: {e})")
                yield hook, None, f"{where} crashed ({type(e).__name__}: {e})"

    def notify(self, name, *args):
        assert name in WATCH, name
        for _ in self._each(name, *args):
            pass

    def collect(self, name, *args):
        assert name in COLLECT, name
        return "".join(text for _, text, _ in self._each(name, *args) if text)

    def collect_items(self, event, *args) -> tuple:
        assert event in COLLECT_ITEMS, event
        return self._collect_values(event, *args)

    def collect_entries(self, event, *args) -> tuple[Entry, ...]:
        assert event in COLLECT_ENTRIES, event
        return self._collect_values(event, *args)

    def _collect_values(self, event, *args):
        return tuple(item for _, items, _ in self._each(event, *args)
                     for item in (items or ()))

    def pipe(self, name, value, *args):
        """`value` handed through every hook that joins `name`, in profile
        order: each may return a new one."""
        assert name in PIPE, name
        for hook in self.hooks:
            method = getattr(hook, name, None)
            if method is None:
                continue
            try:
                found = method(value, *args)
            except Exception as e:
                where = f"{hook!r}.{name}"
                self.errors.append({"where": where, "error": traceback.format_exc()})
                print(f"(warning: {where} crashed: {type(e).__name__}: {e})")
                continue
            if found is not None:
                value = found
        return value

    def decide(self, name, *args):
        """Ask every hook; return the winning decision, or None."""
        assert name in DECIDE, name
        decisions = []
        for _, answer, crash in self._each(name, *args):
            if crash:
                answer = fail_closed(name, crash)
            if answer is not None:
                decisions.append(answer)
        for kind in (Deny, Stop, Park):
            for decision in decisions:
                if isinstance(decision, kind):
                    return decision
        retries = [d for d in decisions if isinstance(d, Retry)]
        if retries:
            return max(retries, key=lambda d: d.delay)
        return None

    def allows(self, name, *args) -> bool:
        """True unless any hook returns False or crashes (fail closed)."""
        assert name in VETO, name
        allowed = True
        for _, answer, crash in self._each(name, *args):
            if crash or answer is False:
                allowed = False
        return allowed


def fail_closed(name, crash):
    """What a crashed decider counts as: the safe answer for that hook."""
    if name in ("before_tool", "approve"):
        return Deny(f"Not run: a bug in the harness ({crash}).")
    if name in ("before_model", "before_model_request", "step_end"):
        return Stop("hook_error", crash)
    # model_error: no Retry, so the turn gives up
    return None
