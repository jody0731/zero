"""The context's size as a fact that comes to ZERO (context/size_note.py): a note
each time the context has grown by `context_note_every_tokens`, with what a
step counts for reading it again and what this turn has used so far; and the
same size in what `usage` returns. In seven real runs ZERO never called
`usage`, so a number kept in a tool it must ask reached nobody; and on a
large window no compaction comes to mark that a turn has grown."""

import re

import assembly  # noqa: F401  (every tool registered)
from components.context import SETTINGS
from components.context.size_note import PROMPTS, noted_marks
from core import entries
from helpers import entry_records
from components.usage.spend import (
    context_tokens, reread_weighted_tokens, turn_reread_weighted_tokens,
)

# DeepSeek Flash's shape: a token from the cache 1/50, an output token 4
PRICE = (0.006, 0.3, 1.2)


def call(prompt, cached=0, completion=10):
    return {"type": "assistant", "prompt_tokens": prompt,
            "cached_tokens": cached, "completion_tokens": completion}


def notes(session):
    return [r.entry for r in session.log.records()
            if entries.has(r.entry, "note") and r.entry.get("kind") == "context_size"]


def test_the_contexts_size_is_the_last_calls_count():
    # Counted by the model's server, never estimated: what the latest call
    # read. None until a call has read the context as it stands
    assert context_tokens(entry_records([{"type": "session"}])) is None
    records = [{"type": "session"}, call(900), {"type": "tool"}, call(1_400)]
    assert context_tokens(entry_records(records)) == 1_400
    # A compaction or a model switch writes the context whole again
    assert context_tokens(entry_records([*records, {"type": "compaction"}])) is None
    switched = {"type": "system", "why": "model", "system_prompt": ""}
    assert context_tokens(entry_records([*records, switched])) is None
    assert context_tokens(
        entry_records([*records, {"type": "compaction"}, call(300)])) == 300
    # New code rewrites the system message around the same conversation
    rebuilt = {"type": "system", "why": "code", "system_prompt": ""}
    assert context_tokens(entry_records([*records, rebuilt])) == 1_400


def test_reading_again_counts_at_the_caches_weight():
    assert reread_weighted_tokens(1) == 0.1
    assert reread_weighted_tokens(100_000) == 10_000
    records = [call(1_000, cached=500), {"type": "tool"},
               call(2_000, cached=1_000),
               # On the fallback model, a local one with no price
               {**call(3_000, cached=3_000), "fallback": "spare-local"}]
    reread = turn_reread_weighted_tokens(entry_records(records))
    assert reread == 4_500 / 10


def test_the_setting_is_a_limit_read_live_and_0_is_off():
    setting = SETTINGS[-1]
    assert setting.name == "context_note_every_tokens"
    assert (setting.group, setting.default, setting.minimum) == (
        "Limits", 100_000, 0)


def test_a_note_comes_each_time_the_context_has_grown_by_the_mark(scripted):
    session, _ = scripted([
        {"tools": [("usage", {})], "prompt_tokens": 500},
        {"tools": [("usage", {})], "prompt_tokens": 1_200, "cached_tokens": 500},
        {"tools": [("usage", {})], "prompt_tokens": 1_500, "cached_tokens": 1_200},
        {"tools": [("usage", {})], "prompt_tokens": 2_100, "cached_tokens": 1_500},
        {"content": "done", "prompt_tokens": 2_300, "cached_tokens": 2_100},
    ], context_note_every_tokens=1_000)
    session.tool_context["active_budget_weighted_tokens"] = 100_000
    session.settings["price"] = PRICE
    session.run_turn("q")
    first, second = notes(session)
    # Past 1,000 at the second call, told before the third; nothing at
    # 1,500; past 2,000 at the fourth, told before the fifth
    assert (first.get("tokens"), second.get("tokens")) == (1_200, 2_100)
    # 1,200 again at 1/50; two calls so far: 1,700 in, 500 of them from the
    # cache, 20 out
    assert first.get("text") == (
        '<notice from="compaction">\nYour context is 1,200 tokens. '
        'Reading it again costs 120 weighted tokens per step. Usage over 2 steps: '
        '1,330 weighted tokens, including 50 for rereads.\n</notice>')
    assert "2,100 tokens" in second.get("text")
    assert "210 weighted tokens per step" in second.get("text")
    assert "Usage over 4 step" in second.get("text")
    kinds = [r.entry.get("kind") if entries.has(r.entry, "note") else "assistant"
             for r in session.log.records()
             if entries.has(r.entry, "assistant_reply") or entries.has(r.entry, "note")]
    assert kinds == ["assistant", "assistant", "context_size", "assistant",
                     "assistant", "context_size", "assistant"]


def test_a_note_at_a_turns_first_step_says_no_turn_so_far(scripted):
    # The turn before ended on the call that passed the mark
    session, _ = scripted([
        {"content": "one", "prompt_tokens": 1_300},
        {"content": "two", "prompt_tokens": 1_400},
    ], context_note_every_tokens=1_000)
    session.tool_context["active_timeout_seconds"] = 60
    session.run_turn("q")
    assert notes(session) == []
    session.run_turn("again")
    [note] = notes(session)
    assert note.get("text") == (
        '<notice from="compaction">\nYour context is 1,300 tokens. '
        'Reading it again costs 130 weighted tokens per step.\n</notice>')


def test_no_context_nag_even_above_the_mark_when_uncapped(scripted):
    session, _ = scripted([{"content": "one", "prompt_tokens": 5000},
                           {"content": "two"}], context_note_every_tokens=100)
    session.run_turn("first")
    session.run_turn("next")
    assert not notes(session)


def test_no_note_with_the_setting_at_0(scripted):
    session, _ = scripted([
        {"tools": [("usage", {})], "prompt_tokens": 5_000},
        {"content": "done", "prompt_tokens": 9_000},
    ], context_note_every_tokens=0)
    session.run_turn("q")
    assert notes(session) == []


def test_the_marks_start_again_when_the_context_is_written_whole():
    # A compaction leaves a smaller context: growing past the mark again is
    # told again; a note left on a part a rewind dropped isn't on the branch
    note = {"type": "note", "kind": "context_size", "tokens": 2_100}
    records = [{"type": "session"}, call(2_100), note]
    assert noted_marks(entry_records(records), 1_000) == 2
    assert noted_marks(entry_records([*records, {"type": "compaction"}]), 1_000) == 0
    rebuilt = {"type": "system", "why": "code", "system_prompt": ""}
    assert noted_marks(entry_records([*records, rebuilt]), 1_000) == 2
    assert noted_marks(entry_records([{"type": "session"}]), 1_000) == 0
    # The setting changed since: the note's size against the mark as it is
    assert noted_marks(entry_records(records), 500) == 4


def test_the_note_is_numbers_and_names_no_means():
    # The closest of the means' facts to a nudge: it says how big and what a
    # step counts, and nothing of what to do about it
    text = PROMPTS.notices["context_size"].split("\n")[1].lower()
    for word in ("compact", "round", "subagent", "should", "must", "consider",
                 "$", "dollar"):
        assert word not in text, word


def test_usage_says_the_contexts_size_and_a_steps_reading(scripted):
    session, _ = scripted([
        {"tools": [("usage", {})], "prompt_tokens": 4_000, "cached_tokens": 0},
        {"content": "done"},
    ])
    session.tool_context["active_budget_weighted_tokens"] = 100_000
    session.settings["price"] = PRICE
    session.run_turn("how much?")
    [result] = [r.entry.get("result") for r in session.log.records()
                if entries.has(r.entry, "tool_result")]
    lines = result.split("\n")
    assert re.match(r"This turn: ", lines[0])
    assert re.match(r"This session in all: ", lines[1])
    assert lines[2] == ("The context now: 4,000 tokens; a step reads it "
                        "again for 400 weighted tokens.")
