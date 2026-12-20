"""What ZERO reads of its means (principle 3: it picks from facts): a plain
turn, a background job, a compaction, a subagent. Each tool's text
says what the means gives and what it costs, in weighted tokens and never
dollars; the system message says whose pick they are and what each is for,
side by side, for the means a session has, with the user's trade between
waiting and weighted tokens."""

import assembly
from core import entries
from core import replay as replay_log
from core import tools
from components.prompt.hooks import means_lines
from components.prompt import SETTINGS as PROMPT_SETTINGS
from components.prompt.prompts import PROMPTS, means_facts


TRADES = {key: PROMPTS.text(key) for key in ("balanced", "least_waiting", "fewest_tokens")}


class OnAServer:
    """A session's subagents as its tools ask of them: on, two levels deep."""

    def can_start(self):
        return True

    def max_depth(self):
        return 2

def on_a_server():
    """What a session on a server hands its tools: its jobs, and
    its subagents."""
    return {"jobs": object(),
            "session_subagents": OnAServer()}


def test_means_are_active_ordered_and_factual():
    lines = means_lines(on_a_server())
    assert len(lines) == 2
    assert "run_command" in lines[0] and "background" in lines[0]
    assert "start_subagent" in lines[1] and "usage" in lines[1]
    assert set(PROMPT_SETTINGS[0].choices) == TRADES.keys()
    for trade, sentence in TRADES.items():
        block = means_facts(lines, trade)
        assert sentence in block and block.endswith("\n".join("- " + line for line in lines))
        assert all(word not in block.lower() for word in ("100,000", "dollar", "must", "never"))
    assert means_lines({}) == [] and means_facts([], "balanced") == ""
    assert means_lines({"jobs": object()}) == lines[:1]
    assert means_lines({**on_a_server(), "session_subagents": None}) == lines[:1]


def test_a_changed_trade_is_read_from_the_sessions_next_turn(
        scripted, monkeypatch):
    # The setting is read as it stands: a change is a new code mark, so the
    # system message is written again when the next turn opens, and only
    # then (the cache is lost once, by the user's own act)
    session, model = scripted([{"content": "one"}, {"content": "two"}],
                              time_or_tokens="balanced")
    monkeypatch.setitem(
        tools.TOOLS["job"]["metadata"]["prompt"], "means", "a means: its test's.",
    )
    session.run_turn("q")
    assert TRADES["balanced"] in model.calls[0][0]["content"]
    session.tool_context["limits"].fixed["time_or_tokens"] = "least_waiting"
    session.run_turn("again")
    assert TRADES["least_waiting"] in model.calls[1][0]["content"]
    assert TRADES["balanced"] not in model.calls[1][0]["content"]
    rebuilt = [
        r for r in session.log.records() if entries.has(r.entry, "system_prompt")
    ]
    assert [r.entry.get("why") for r in rebuilt] == ["code"]


def test_a_changed_means_line_is_new_code(scripted, monkeypatch):
    # The system message holds the lines, so a changed one rebuilds it
    session, _ = scripted([])
    session.tool_context.update(on_a_server())
    before = assembly.prefix_mark(session)
    monkeypatch.setitem(
        tools.TOOLS["job"]["metadata"]["prompt"], "means", "job: other",
    )
    assert assembly.prefix_mark(session) != before


def test_a_new_sessions_system_message_is_written_at_its_first_turn(
        scripted, monkeypatch):
    # A server hands a session its jobs, and its subagents once
    # it is built: written as built, the first record held no means, and its
    # code mark (taken at the first turn) never told the two apart
    line = "a means handed over later: its test's."
    monkeypatch.setitem(
        tools.TOOLS["job"]["metadata"]["prompt"], "means",
        lambda context: context.get("handed_over_later"),
    )
    session, model = scripted([{"content": "hi"}])
    assert "You can choose how" not in session.entries[0].get("text")
    session.tool_context["handed_over_later"] = line
    session.run_turn("q")
    first = session.log.records()[0]
    assert entries.has(first.entry, "header")
    assert f"- {line}\n" in entries.project(replay_log.system_entry(first))
    assert model.calls[0][0]["content"] == entries.project(
        replay_log.system_entry(first)
    )
    assert first.entry.get("prefix_mark") == assembly.prefix_mark(session)
