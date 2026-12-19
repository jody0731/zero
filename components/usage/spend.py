"""Sessions use one model-independent token budget. USD totals require
verified prices for every model call.

A whole log counts, every branch: a part a rewind left behind cost what it
cost. A fork's copied records are its parent's, so its use starts after
them. The working time is each ended turn's own (`agent_seconds`), and the
open turn's so far, its waits on the user left out.
"""

import math
import os
import threading
from dataclasses import dataclass, fields
from datetime import datetime
from hashlib import blake2b
from pathlib import Path

from core import attribution, entries, replay, timeline
from core.llm import usage_counts


TOKEN_WEIGHTS = (0.10, 4.0)


def billed_price(settings):
    return None if settings.get("billing") == "subscription" else settings.get("price")


def own_price(entry, price, fallback_price=None):
    """The price of the model that made an assistant record's call: when it
    ran on the fallback model (core/loop.py names it), the price the record
    carries, else `fallback_price` (an older log's); otherwise `price`."""
    if entry.get("fallback"):
        if entry.get("billing") == "subscription":
            return None
        return entry.get("price", entry.get("fallback_price", fallback_price))
    return entry.get("price", price)


def call_weighted_tokens(prompt, cached, completion):
    """Only verified cache hits reduce the budget charged for a prompt."""
    prompt, cached, completion = usage_counts(prompt, cached, completion)
    cache, output = TOKEN_WEIGHTS
    prompt, cached, completion = prompt or 0, cached or 0, completion or 0
    return (prompt - cached) + cached * cache + completion * output


def record_weighted_tokens(record):
    entry = record.entry
    return call_weighted_tokens(
        entry.get("prompt_tokens"), entry.get("cached_tokens"),
        entry.get("completion_tokens"),
    )


def turn_weighted_tokens(records):
    return sum(record_weighted_tokens(r) for r in records
               if entries.has(r.entry, "assistant_reply"))


def context_tokens(records):
    """The context's size as the model's server last counted it: the tokens
    the latest model call read; None with no call since the context was
    last written whole (a new session, a compaction, a model switch). New
    code rewrites the system message around the same conversation, and the
    count holds near enough. Counted, never estimated: what came since that
    call isn't in it."""
    for record in reversed(records):
        entry = record.entry
        if entries.has(entry, "system_prompt") and entry.get("why") == "code":
            continue
        if replay.starts_context(entry):
            break
        if entries.has(entry, "assistant_reply") and (prompt := entry.get(
            "prompt_tokens"
        )):
            return prompt
    return None


def reread_weighted_tokens(tokens):
    return tokens * TOKEN_WEIGHTS[0]


def turn_reread_weighted_tokens(records):
    return reread_weighted_tokens(sum(
        timeline.recorded_usage(r.entry)[1] or 0 for r in records
        if entries.has(r.entry, "assistant_reply")))


def total_dollars(amounts):
    total = 0.0
    for amount in amounts:
        if amount is None:
            return None
        total += amount
    return total


def call_dollars(prompt, cached, completion, price):
    """One model call's cost at `price`; nothing without one."""
    prompt, cached, completion = usage_counts(prompt, cached, completion)
    if not price or None in (prompt, cached, completion):
        return None
    hit, miss, out = price
    return (cached * hit + (prompt - cached) * miss + completion * out) / 1e6


def record_dollars(record, price, fallback_price=None):
    """An assistant record's cost at its own model's price (USD per 1M
    tokens: cache hit, miss, output)."""
    entry = record.entry
    if (amount := entry.get("billed_dollars")) is not None:
        return amount
    return call_dollars(entry.get("prompt_tokens"), entry.get("cached_tokens"),
                        entry.get("completion_tokens"),
                        own_price(entry, price, fallback_price))


def turn_dollars(records, price, fallback_price=None):
    """What a turn's model calls cost, each at its own model's price."""
    return total_dollars(record_dollars(r, price, fallback_price) for r in records
               if entries.has(r.entry, "assistant_reply"))


@dataclass
class Use:
    """Working seconds, and the tokens of the model calls: weighted, and by
    kind."""

    seconds: float = 0.0
    weighted_tokens: float = 0.0
    prompt_tokens: int = 0
    cached_tokens: int = 0
    completion_tokens: int = 0
    dollars: float | None = 0.0

    def __add__(self, other):
        return Use(**{
            f.name: (total_dollars((self.dollars, other.dollars)) if f.name == "dollars"
                     else getattr(self, f.name) + getattr(other, f.name))
            for f in fields(self)
        })

    def add_call(self, record, settings):
        self.weighted_tokens += record_weighted_tokens(record)
        self.dollars = total_dollars((self.dollars, record_dollars(
            record, billed_price(settings), settings.get("fallback_price"),
        )))
        prompt, cached, completion = timeline.recorded_usage(record.entry)
        self.prompt_tokens += prompt or 0
        self.cached_tokens += cached or 0
        self.completion_tokens += completion or 0

    def minutes(self):
        return self.seconds / 60


def open_seconds(records, now=None):
    """The open turn's working time so far, leaving out waits and restarts."""
    now = now or datetime.now().astimezone().isoformat()
    seconds, waited = timeline.turn_times(records, end_at=now)
    return max(seconds - waited, 0.0)


def turn_use(records, settings, now=None):
    """The open turn's use from its records."""
    use = Use(seconds=open_seconds(records, now))
    for record in records:
        if entries.has(record.entry, "assistant_reply"):
            use.add_call(record, settings)
    return use


def turn_usage_receipt(records, settings, *, elapsed_seconds=None):
    """Build the canonical 5-field `usage` receipt dict for a settled turn."""
    weighted = turn_weighted_tokens(records)
    input_tokens = 0
    cached_tokens = 0
    output_tokens = 0
    for record in records:
        if entries.has(record.entry, "assistant_reply"):
            prompt, cached, completion = timeline.recorded_usage(record.entry)
            input_tokens += prompt or 0
            cached_tokens += cached or 0
            output_tokens += completion or 0
    if elapsed_seconds is None:
        secs, _ = timeline.turn_times(records)
        elapsed_seconds = secs
    return {
        "weighted_tokens": round(float(weighted), 4),
        "input_tokens": input_tokens,
        "cached_tokens": cached_tokens,
        "output_tokens": output_tokens,
        "elapsed_seconds": round(max(float(elapsed_seconds or 0.0), 0.0), 3),
    }


def branch_turn_usage_receipt(records, *, elapsed_seconds=None, settings=None):
    """Build the 5-field `usage` receipt from the open turn at the end of `records`."""
    branch = timeline.branch(records) if records else ()
    pending = timeline.unfinished_turn(branch) if branch else ()
    branch_settings = timeline.settings_now(branch) if branch else {}
    resolved_settings = {**(settings or {}), **branch_settings}
    return turn_usage_receipt(pending, resolved_settings, elapsed_seconds=elapsed_seconds)


class LogUse:
    """A log's use in all. Reuse the subtotal for a verified byte prefix and
    parse the new whole lines. A fork's copied records count for its parent."""

    def __init__(self, path):
        self.path = Path(path)
        self.lock = threading.Lock()
        self.reset()

    def reset(self):
        self.file_id = None
        self.stamp = None
        self.offset = 0
        self.prefix_hasher = blake2b()
        self.previous = None
        self.ended = Use()
        self.settings = {}
        # The open turn's records: its time and calls count until it ends
        self.open = []
        self.copied_to = 0
        self.missing = False
        self.damaged = False

    def take(self, record):
        self.previous = record
        entry = record.entry
        if entries.has(entry, "header"):
            self.copied_to = attribution.copied_through(record)
        settings = entry.get("settings") or {}
        if "price" in settings:
            self.settings = settings
        if record.seq <= self.copied_to:
            return
        if timeline.is_turn_input(entry) and not entry.get("steer"):
            self.open = [record]
        elif entries.has(entry, "turn_end"):
            for r in self.open:
                if entries.has(r.entry, "assistant_reply"):
                    self.ended.add_call(r, self.settings)
            self.ended.seconds += entry.get("agent_seconds") or 0.0
            self.open = []
        elif self.open:
            self.open.append(record)

    def read(self, now=None):
        """The use so far: the ended turns', and the open one's up to now."""
        return self.read_report(now)[0]

    def read_report(self, now=None) -> tuple[Use, bool, bool]:
        with self.lock:
            use = self._read_locked(now)
            return use, self.missing or self.previous is None, self.damaged

    def _read_locked(self, now):
        try:
            with self.path.open("rb") as stream:
                stat = os.fstat(stream.fileno())
                file_id = (stat.st_dev, stat.st_ino)
                stamp = stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns
                if self.file_id == file_id and self.stamp == stamp and not self.damaged:
                    return self.total(now)
                data = stream.read(stat.st_size)
        except FileNotFoundError:
            self.reset()
            self.missing = True
            return self.total(now)

        captured = memoryview(data)
        if (self.file_id != file_id or self.damaged or self.offset > len(data)
                or blake2b(captured[:self.offset]).digest() != self.prefix_hasher.digest()):
            self.reset()
        start = self.offset
        parts = data[start:].split(b"\n")
        try:
            for line in parts[:-1]:
                if line.strip():
                    self.take(timeline.read_line(line, self.previous))
        except (timeline.OldLog, timeline.NewerLog):
            self.reset()
            raise
        except (ValueError, TypeError, KeyError, RecursionError):
            return self.read_prefix(data, file_id, stamp, now)
        self.file_id = file_id
        self.stamp = stamp
        self.offset = len(data) - len(parts[-1])
        self.prefix_hasher.update(captured[start:self.offset])
        self.damaged = bool(parts[-1])
        return self.total(now)

    def read_prefix(self, data, file_id, stamp, now):
        self.reset()
        prefix = timeline.read_prefix(data, self.path.stem)
        for record in prefix.records:
            self.take(record)
        self.file_id = file_id
        self.stamp = stamp
        self.damaged = prefix.invalid_offset is not None
        self.offset = prefix.invalid_offset if self.damaged else len(data)
        self.prefix_hasher.update(memoryview(data)[:self.offset])
        return self.total(damage_cutoff(prefix, now))

    def total(self, now):
        return self.ended + turn_use(self.open, self.settings, now)


def _timestamp(iso):
    return datetime.fromisoformat(iso).timestamp() if iso else None


def records_use(records, now=None, *, until=None, closing_agent_seconds=None):
    """Usage from an in-memory record sequence, optionally cut off at `until`."""
    view = LogUse(Path())
    cutoff = _timestamp(until) if until is not None else None
    for record in records:
        if cutoff is not None and record.time is not None and _timestamp(record.time) > cutoff:
            if (
                entries.has(record.entry, "header")
                or (entries.has(record.entry, "note") and record.entry.get("kind") == "upgraded")
                or record.entry.get("upgraded")
            ):
                view.take(record)
                continue
            break
        view.take(record)
    if closing_agent_seconds is not None:
        for record in view.open:
            if entries.has(record.entry, "assistant_reply"):
                view.ended.add_call(record, view.settings)
        view.ended.seconds += closing_agent_seconds
        view.open = []
        return view.ended
    return view.total(until if until is not None else now)


# Each log's reader, by path, kept while ZERO runs. An unchanged log's use is
# already cached. The most read last stay, up to READERS_KEPT.
READERS = {}
READERS_KEPT = 64
READERS_LOCK = threading.Lock()


def damage_cutoff(prefix, requested):
    if prefix.invalid_offset is not None and not prefix.is_torn_tail:
        cutoff = prefix.cutoff_at
        if cutoff is not None and (requested is None or _timestamp(cutoff) < _timestamp(requested)):
            return cutoff
    return requested


def log_use_report(path, now=None, *, until=None):
    """Return usage, missing history, and damage from one captured read."""
    if until is None:
        with READERS_LOCK:
            reader = READERS.pop(str(path), None) or LogUse(path)
            READERS[str(path)] = reader
            while len(READERS) > READERS_KEPT:
                READERS.pop(next(iter(READERS)))
        return reader.read_report(now)
    path = Path(path)
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return Use(), True, False
    prefix = timeline.read_prefix(data, path.stem)
    use = records_use(prefix.records, until=damage_cutoff(prefix, until))
    return use, not prefix.records, prefix.invalid_offset is not None


def log_use(path, now=None):
    """The use in all of the log at `path`."""
    return log_use_report(path, now)[0]


def forget_log(path):
    """The log at `path` is gone (its session deleted): its reader too."""
    with READERS_LOCK:
        READERS.pop(str(path), None)


def dollars_text(amount):
    """Dollars as the user's screens show them: to the cent, and an amount
    under a cent to its first two figures ($0.0017), so a small use isn't
    $0.00."""
    if amount is None:
        return "Cost unavailable"
    if amount <= 0 or amount >= 0.01:
        return f"${amount:,.2f}"
    places = 1 - math.floor(math.log10(amount))
    return f"${amount:.{places}f}"


def tokens_text(weighted_tokens):
    """Weighted tokens as the model reads them: "33,064 weighted tokens"."""
    return f"{round(weighted_tokens):,} weighted tokens"


def describe(use):
    """A use as the model reads it: "12 min, 210,000 tokens in (92% from the
    cache) and 3,100 out: 33,064 weighted tokens"; under a minute in seconds,
    under ten minutes to a tenth, so a use just past its estimate reads past
    it."""
    minutes = round(use.minutes())
    if use.seconds < 60:
        took = f"{max(round(use.seconds), 0)} s"
    elif use.minutes() < 10:
        took = f"{use.minutes():.1f} min"
    elif minutes < 60:
        took = f"{minutes} min"
    else:
        hours, rest = divmod(minutes, 60)
        took = f"{hours} h {rest} min" if rest else f"{hours} h"
    if not use.prompt_tokens:
        return f"{took}, {tokens_text(use.weighted_tokens)}"
    share = round(100 * use.cached_tokens / use.prompt_tokens)
    return (f"{took}, {use.prompt_tokens:,} tokens in ({share}% from the cache) "
            f"and {use.completion_tokens:,} out: "
            f"{tokens_text(use.weighted_tokens)}")


class SessionUse:
    """What one session's `usage` tool reads: this turn's and the session's
    own use, from its log; and, where a server hands one in, its subagents'
    (`subagents()`, the subagents' service: each with its id, title, state,
    use and the estimate it was started with)."""

    def __init__(self, session_of):
        # The session, a callable: a switch builds it again
        self.session_of = session_of
        self.subagents = None
        self.ancestor_budget_exceeded = None

    def turn(self):
        session = self.session_of()
        records = session.log.unfinished_turn()
        return turn_use(records, session.settings)

    def own(self):
        return log_use(self.session_of().log.path)

    def subtree_weighted_tokens(self):
        """Total weighted tokens spent by this session plus any wired subagents."""
        total = self.own().weighted_tokens
        if self.subagents is not None:
            for item in self.subagents():
                use = item.get("use")
                if use is not None:
                    total += use.weighted_tokens
        return total

    def context(self):
        """The context's size now and what a step counts for reading it
        again: (tokens, weighted tokens); None before a call has read the
        context as it stands."""
        session = self.session_of()
        tokens = context_tokens(session.log.branch())
        if tokens is None:
            return None
        return tokens, reread_weighted_tokens(tokens)
