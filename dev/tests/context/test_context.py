"""The context kept under its line (context/): its size and room, a
compaction before the next call when it doesn't fit (old outputs cleared,
then a handoff), ZERO's and the user's own, the refusal net, and each result
past its share saved whole in the session's results folder."""

import json
import sqlite3
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import httpx2
import pytest
from openai import APIConnectionError, BadRequestError

import assembly
import settings
from components.context import compaction, entries as context_entries, results, room
from components.context.compaction import instruction_tokens
from components.context.hooks import (
    COMES_NEXT, COMPACTION_NEXT, LEAST_PREVIEW_TOKENS, MAX_PREVIEW_TOKENS,
    Context, preview, too_long,
)
from components.context.results import folder_of
from components.prompt.instructions import Instructions
from core import entries, replay, timeline
from core.hooks import Hook, Stop
from dev.evalkit.scripted import ScriptedModel
from helpers import entry_records, tool_results, unsent, wire_entries
from server.runtime import Message, Runtime
from sessions.log import Log, write_copy

REQUEST = httpx2.Request("POST", "http://test")


def bash(command, **usage):
    return {"tools": [("run_command", {"command": command})], **usage}


def printed(chars):
    """A command that prints `chars` characters."""
    return f"head -c {chars} /dev/zero | tr '\\0' x"


def saved_answer(session):
    return records_of(session, "turn_end")[-1].entry.get("answer")


def records_of(session, trait):
    return [r for r in session.log.records() if entries.has(r.entry, trait)]


# ------------------------------------------------------- size and room


def test_with_no_count_from_the_server_a_token_is_a_byte():
    # A byte-level tokenizer gives no byte two tokens, so this never counts
    # low: digits and rare characters come to a token a byte (a local
    # model's tokenizer, measured), where three bytes a token counted them a third
    assert room.tokens("abc") == 3
    assert room.tokens("中文") == 6


def test_with_bytes_a_token_learned_text_is_its_bytes_over_them():
    assert room.tokens("abcdefgh", 4) == 2
    # Never low by the rounding, and a whole number at a learned 2.86 (the
    # first live run read "about 7,747.0 tokens")
    assert room.tokens("abcdefghi", 4) == 3
    assert room.tokens("abcdefghi", 2.86) == 4
    assert isinstance(room.tokens("abcdefghi", 2.86), int)


def learned(*steps):
    """Records of calls, each `(prompt_tokens, result's characters)`: a call,
    then its result; what came between two calls in bytes, as ZERO sends it."""
    records = []
    for n, (tokens, chars) in enumerate(steps):
        records.append({"type": "assistant", "prompt_tokens": tokens,
                        "message": {"role": "assistant", "content": f"s{n}"}})
        records.append({"type": "tool", "call": f"c{n}", "result": "x" * chars})
    return entry_records(records)


def step_bytes(records, start):
    """The bytes from records[start] up to the next call."""
    end = next(i for i in range(start + 1, len(records))
               if entries.has(records[i].entry, "assistant_reply"))
    return sum(room.entry_tokens(replay.model_entry(r))
               for r in records[start:end])


def test_bytes_a_token_is_the_least_over_the_sessions_newest_counted_steps():
    assert room.bytes_a_token(learned((1_000, 4_000))) is None
    records = learned((1_000, 4_000), (2_000, 6_000), (4_000, 0))
    first, second = step_bytes(records, 0), step_bytes(records, 2)
    assert room.bytes_a_token(records) == min(first / 1_000, second / 2_000)
    # A step too small to tell is passed over
    small = learned((1_000, 10), (1_005, 4_000), (2_000, 0))
    assert room.bytes_a_token(small) == step_bytes(small, 2) / 995
    # A compaction between two calls: that pair isn't a step
    split = learned((1_000, 4_000), (2_000, 0))
    split.insert(2, {"type": "compaction"})
    assert room.bytes_a_token(entry_records(split)) is None
    # Another model's tokenizer: its own steps only
    switched = learned((1_000, 4_000), (2_000, 0))
    switched.insert(2, {"type": "system", "why": "model", "system_prompt": ""})
    switched += learned((3_000, 8_000), (5_000, 0))
    switched = entry_records(switched)
    assert room.bytes_a_token(switched) == step_bytes(switched, 5) / 2_000
    # Never fewer than a byte a token
    dense = learned((1_000, 4_000), (9_000, 0))
    assert room.bytes_a_token(dense) == 1


def test_the_estimate_learns_from_the_servers_counts_where_it_refuses(
    scripted, monkeypatch,
):
    # 6.3's "never low", narrowed: a low guess where the
    # server refuses an overlong request is caught by the refusal net (one
    # compaction, then the call again); where it may cut one silently, or no
    # step has counted yet, a token a byte stays
    from components.context.hooks import counter, bytes_a_token
    session, _ = scripted([{"content": "ok"}])
    session.run_turn("q")
    monkeypatch.setattr(room, "bytes_a_token", lambda records: 4.0)
    session.model.server.refuses_overlong_requests = False
    assert counter(session)("x" * 4_000) == 4_000
    session.model.server.refuses_overlong_requests = True
    assert counter(session)("x" * 4_000) == 1_000
    assert bytes_a_token(session) == 4.0
    monkeypatch.setattr(room, "bytes_a_token", lambda records: None)
    assert counter(session)("x" * 4_000) == 4_000
    # The server's own count still comes first
    monkeypatch.setattr(room, "bytes_a_token", lambda records: 4.0)
    session.model.count_tokens = lambda text: 7
    assert counter(session)("x" * 4_000) == 7


def test_a_preview_fills_its_tokens_at_the_bytes_a_token_learned():
    from components.context.hooks import preview
    text = "\n".join("line %04d " % n + "y" * 40 for n in range(2_000))
    one = preview(text, 200)
    four = preview(text, 200, 4)
    assert len(one.encode()) <= 200 + 100
    assert 600 < len(four.encode()) <= 800 + 100


def test_the_line_is_the_setting_or_the_window_and_never_past_the_window():
    assert room.line({"compact_at_tokens": None}, 1_000_000) == 1_000_000
    assert room.line({"compact_at_tokens": 200_000}, 1_000_000) == 200_000
    assert room.line({"compact_at_tokens": 400_000}, 262_144) == 262_144


def test_the_headroom_is_the_reply_the_handoff_and_its_instructions():
    # No margin: what isn't counted is counted high
    limits = settings.LiveSettings()
    assert room.headroom(1_000_000, 300, limits) == 8_000 + 8_000 + 300
    # A small window gives each part an eighth of its line at most
    assert room.headroom(32_768, 300, limits) == 4_096 * 2 + 300
    # Each part is its own setting
    limits = {"reply_room_tokens": 2_000, "handoff_room_tokens": 5_000}
    assert room.headroom(1_000_000, 300, limits) == 2_000 + 5_000 + 300


def test_the_size_is_the_last_count_and_an_estimate_of_what_came_after(scripted):
    session, _ = scripted([bash("echo hi", prompt_tokens=5_000),
                           {"content": "ok", "prompt_tokens": 6_000}])
    session.run_turn("q")
    size = room.measure(session.log.records(), session.entries,
                        session.tool_schemas())
    after = session.entries[-1]
    assert entries.project(after) == "ok"
    assert size.tokens == 6_000 + room.entry_tokens(after)
    assert size.estimated == room.entry_tokens(after)


def test_the_size_takes_the_servers_count_of_what_came_after(scripted):
    session, _ = scripted([{"content": "ok", "prompt_tokens": 6_000}])
    session.run_turn("q")
    size = room.measure(session.log.records(), session.entries,
                        session.tool_schemas(), tokens=lambda text: 7)
    assert size.tokens == 6_000 + 7


def test_a_counted_context_reuses_the_branch_and_skips_schemas(scripted, monkeypatch):
    session, _ = scripted([{"content": "ok", "prompt_tokens": 1_000}])
    # Leave room for the full tool schemas when the system message is rebuilt.
    session.model.server.context_window = 65_536
    session.run_turn("first")
    turn = session.open_turn("next")
    branch = session.log.branch
    tool_schemas = session.tool_schemas
    reads = []

    def branch_read():
        reads.append("branch")
        return branch()

    def schema_read():
        reads.append("schemas")
        return tool_schemas()

    monkeypatch.setattr(session.log, "branch", branch_read)
    monkeypatch.setattr(session, "tool_schemas", schema_read)
    session.model.server.refuses_overlong_requests = True
    hook = context_hook(session)
    assert hook.before_model(SimpleNamespace(turn=turn)) is None
    assert reads == ["branch"]

    session.rebuild_system("code")
    reads.clear()
    assert hook.before_model(SimpleNamespace(turn=turn)) is None
    assert reads == ["branch", "schemas"]


def test_a_result_is_sized_by_the_servers_count_where_it_gives_one(scripted):
    session, model = scripted([bash(printed(60_000)), {"content": "ok"}])
    session.model.count_tokens = lambda text: len(text) // 100
    session.run_turn("q")
    [result] = tool_results(session)
    assert "x" * 60_000 in result


def test_new_code_keeps_the_count_and_adds_the_system_message_and_tools(scripted):
    # A restart on new code rewrote the system message around a
    # conversation the last call counted on the same model: counted a token
    # a byte instead, 244k tokens came to 1.02M and compacted for nothing
    session, _ = scripted([{"content": "ok", "prompt_tokens": 6_000}])
    session.run_turn("q")
    session.rebuild_system("code")
    size = room.measure(session.log.records(), session.entries,
                        session.tool_schemas())
    [reply] = [m for m in session.entries if entries.has(m, "assistant_reply")]
    [system] = [m for m in session.entries if entries.has(m, "system_prompt")]
    schema_bytes = httpx2.Request("POST", "http://test", json=session.tool_schemas()).content
    added = room.entry_tokens(system) + len(schema_bytes)
    assert size.estimated == room.entry_tokens(reply) + added
    assert size.tokens == 6_000 + size.estimated


def test_a_model_switch_estimates_the_whole_context(scripted):
    # Another model's tokenizer: the last call's count doesn't hold
    session, _ = scripted([{"content": "ok", "prompt_tokens": 6_000}])
    session.run_turn("q")
    session.rebuild_system("model")
    size = room.measure(session.log.records(), session.entries,
                        session.tool_schemas())
    assert size.tokens == size.estimated > 0


def test_after_a_compaction_the_whole_context_is_estimated(scripted):
    session, _ = scripted([{"content": "one"}, {"content": "two"}])
    session.run_turn("first")
    session.run_turn("second")
    first = records_of(session, "assistant_reply")[1]
    compaction.write_compaction(
        session, reason="user", summary="H.", kept_from=first.seq, cleared={},
    )
    size = room.measure(session.log.records(), session.entries,
                        session.tool_schemas())
    assert size.tokens == size.estimated > 0


def test_the_fixed_part_is_never_more_than_a_counted_prompt():
    # 7.3's eval on a server that counts nothing: the system message and
    # the tools came to 25k a token a byte where the first call counted
    # 6.4k in all, so a fresh context's room read as below zero and a
    # 120-line read was refused. Every prompt holds them: the smallest one
    # counted is never low
    messages = [{"role": "system", "content": "s" * 20_000}]
    schemas = [{"name": "t" * 5_000}]
    conversation = wire_entries(messages)
    estimate = room.fixed_tokens([], conversation, schemas)
    assert estimate > 25_000
    calls = [{"type": "assistant", "prompt_tokens": 9_000},
             {"type": "assistant", "prompt_tokens": 6_400},
             {"type": "assistant", "prompt_tokens": 12_000}]
    assert room.fixed_tokens(entry_records(calls), conversation, schemas) == 6_400
    # Another model counts its own way: only calls since the switch
    switched = calls + [{"type": "system", "why": "model", "system_prompt": ""},
                        {"type": "assistant", "prompt_tokens": 7_100}]
    assert room.fixed_tokens(entry_records(switched), conversation, schemas) == 7_100
    new_code = calls + [{"type": "system", "why": "code", "system_prompt": ""}]
    assert room.fixed_tokens(entry_records(new_code), conversation, schemas) == 6_400
    # Fewer than the estimate's own count where the server counts
    assert room.fixed_tokens(
        entry_records(calls), conversation, schemas, tokens=lambda text: 3,
    ) == 6


def test_a_user_message_and_the_reply_to_it_are_never_cut_apart():
    def record(seq, kind, size=10):
        found = {"seq": seq, "time": "2026-11-07T23:00:00-05:00", "type": kind}
        if kind == "user":
            return {**found, "text": "x" * size}
        if kind == "tool":
            return {**found, "call": f"c{seq}", "result": "y" * size}
        calls = [{"id": f"c{seq + 1}", "type": "function",
                  "function": {"name": "run_command", "arguments": "{}"}}]
        message = {"role": "assistant", "content": "z" * size}
        if kind == "called":
            message["tool_calls"] = calls
            found["type"] = "assistant"
        return {**found, "message": message}
    body = [record(1, "user", 900), record(2, "assistant"),
            record(3, "user", 900), record(4, "assistant", 30),
            record(5, "user", 900)]
    # The newest message fits the budget, its turn before it doesn't: the
    # reply to part 3 stays with part 3, in the handoff
    assert compaction.kept_from(entry_records(body), 400) == 4
    # Mid-turn, a reply after a result may start the kept steps
    body = [record(1, "user", 9), record(2, "called"), record(3, "tool", 900),
            record(4, "called"), record(5, "tool", 30)]
    assert compaction.kept_from(entry_records(body), 100) == 3


# ------------------------------------------- compacted before the call


def test_a_context_past_its_line_gets_a_handoff_before_the_next_call(scripted):
    long = "word " * 9_000
    session, model = scripted([
        {"content": "one"},
        {"content": "two", "prompt_tokens": 20_000},
        {"content": "## The user's requests: …"},
        {"content": "three"},
    ])
    session.run_turn("first " + long)
    session.run_turn("second")
    assert session.run_turn("third " + long) == "answered"
    [record] = records_of(session, "compaction_handoff")
    assert record.entry.get("reason") == "line"
    assert replay.boundary_summary(record.entry) == "## The user's requests: …"
    third = records_of(session, "user_message")[-1]
    assert record.entry.get("kept_from") == third.seq
    assert record.entry.get("tokens_before") > 20_000
    assert record.entry.get("handoff_call")["prompt_tokens"] > 0
    # The handoff call: the conversation as last sent, then the instructions
    handoff_call = model.calls[2]
    assert unsent(handoff_call[-1]["content"]).startswith('<notice from="compaction">')
    assert handoff_call[-2]["content"] == "two"
    # The model's next call reads the new system message, the handoff and
    # the step kept
    after = model.calls[3]
    assert after[0]["content"] == entries.project(replay.system_entry(record))
    assert after[1]["content"].endswith("## The user's requests: …")
    assert unsent(after[2]["content"]).startswith("third ")
    assert after[3]["content"] == context_entries.compacted(record.entry)
    line = record.entry.get("line")
    assert f"of the {line:,} it is kept under" in after[3]["content"]
    assert len(after) == 4


def test_at_the_line_clearing_is_enough_when_it_leaves_room_for_the_next_steps(
    scripted,
):
    # The scripted model's count grows 100 tokens a call: room for three
    # such steps is 300 tokens
    steps = [bash(printed(1_200 + n)) for n in range(30)] + [{"content": "done"}]
    session, model = scripted(steps)
    session.run_turn("q")
    calls = len(model.calls)
    record = compaction.compact(session, "line", 100_000,
                                folder_of(session.log.path),
                                limits=settings.LiveSettings())
    assert len(model.calls) == calls
    assert record.entry.get("summary") is None and record.entry.get("cleared")
    first, path = next(iter(record.entry.get("cleared").items())), None
    seq, line = first
    assert line.startswith("[Output cleared from view: ")
    path = Path(line.rsplit(" saved whole in ", 1)[1].rstrip(".]"))
    original = next(r for r in session.log.records() if str(r.seq) == seq)
    assert path.read_text() == original.entry.get("result")
    assert path.parent == folder_of(session.log.path)
    # The newest steps keep their outputs, and the clearing says where it
    # happened and what it left
    assert entries.project(session.entries[-2]) == "done"
    assert entries.project(session.entries[-1]).startswith("<notice from=\"compaction\">\nCompacted ")
    assert record.entry.get("cleared_only") is True
    kept = [m for m in session.entries if entries.has(m, "tool_result")]
    assert "x" * 1_000 in entries.project(kept[-1])
    headroom = room.headroom(100_000, instruction_tokens(), settings.LiveSettings())
    assert 100_000 - headroom - record.entry.get("tokens_after") >= 3 * 100


def test_at_the_line_clearing_that_leaves_too_little_room_hands_off(
    scripted, monkeypatch,
):
    # Room for more steps than the line holds, at the session's pace
    monkeypatch.setattr(compaction, "CLEARED_ENOUGH_STEPS", 10_000)
    steps = [bash(printed(1_200 + n)) for n in range(30)] + [{"content": "done"}]
    steps += [{"content": "the handoff"}]
    session, model = scripted(steps)
    session.run_turn("q")
    record = compaction.compact(session, "line", 100_000,
                                folder_of(session.log.path),
                                limits=settings.LiveSettings())
    assert replay.boundary_summary(record.entry) == compaction.with_references(
        "the handoff", (), record.entry.get("saved"))
    assert "cleared_only" not in record.entry.fields


def test_the_pace_is_the_mean_growth_between_counted_calls():
    def call(tokens):
        return {"type": "assistant", "prompt_tokens": tokens}

    assert room.tokens_a_step(entry_records([call(1_000)])) is None
    records = [call(1_000), call(1_400), call(2_000),
               # A compaction between two calls: that pair isn't a step's
               {"type": "compaction"}, call(500), call(700)]
    assert room.tokens_a_step(entry_records(records)) == (400 + 600 + 200) / 3
    # The newest steps only
    many = [call(n * 100) for n in range(1, 40)] + [call(9_000)]
    pace = room.tokens_a_step(entry_records(many))
    assert pace == (19 * 100 + 5_100) / room.PACE_STEPS


def test_a_handoff_names_the_saved_outputs_and_the_kept_steps_stay_whole(
    scripted,
):
    steps = [bash(printed(1_200 + n)) for n in range(12)]
    steps += [{"content": "done"}, {"content": "the handoff"}]
    session, model = scripted(steps)
    session.run_turn("q " + "word " * 4_000)
    record = compaction.compact(session, "user", 16_000,
                                folder_of(session.log.path),
                                limits=settings.LiveSettings())
    assert replay.boundary_summary(record.entry) == compaction.with_references(
        "the handoff", (), record.entry.get("saved"))
    ask = model.calls[-1][-1]["content"]
    assert "## Saved outputs" not in ask
    assert str(folder_of(session.log.path)) not in ask
    assert "## Saved outputs" in replay.boundary_summary(record.entry)
    assert record.entry.get("saved")
    for line in record.entry.get("saved"):
        path = compaction.path_in(line)
        assert Path(path).exists()
        assert replay.boundary_summary(record.entry).count("- " + path + "\n") == 1 or (
            replay.boundary_summary(record.entry).endswith("- " + path))


@pytest.mark.parametrize("fresh", [False, True])
def test_handoff_keeps_the_original_whole_output_instead_of_saving_the_preview(
        scripted, fresh):
    session, _ = scripted([bash(printed(60_000)), {"content": "ok"},
                           {"content": "newest"}, {"content": "the handoff"}])
    session.run_turn("q")
    [result] = records_of(session, "tool_result")
    path = Path(result.entry.get("saved_path"))
    assert "x" * 60_000 in path.read_text()
    assert "x" * 60_000 not in result.entry.get("result")
    session.run_turn("next")
    limits = settings.LiveSettings()
    if fresh:
        record = compaction.fresh(
            session, f"the handoff\n## Saved outputs\n- {path}\n- invented", 16_000,
            limits=limits, reason="user",
        )
    else:
        record = compaction.compact(session, "user", 16_000, folder_of(session.log.path),
                                    limits=limits)
        assert "saved whole in " in record.entry.get("saved")[0]
    assert list(path.parent.iterdir()) == [path]
    assert list(map(compaction.path_in, record.entry.get("saved"))) == [str(path)]
    assert replay.boundary_summary(record.entry) == f"the handoff\n\n## Saved outputs\n- {path}"
    recovered = {result.seq: ((result.entry, result.seq + 1),)}
    end = replace(result, entry=records_of(session, "turn_end")[0].entry)
    saved = compaction.saved_outputs(None, {}, [end], recovered)
    assert list(map(compaction.path_in, saved)) == [str(path)]


def test_the_handoff_is_asked_for_as_a_template():
    plain = compaction.handoff_instructions("line")
    headings = [line for line in plain.splitlines() if line.startswith("## ")]
    assert headings == ["## Current state & answer", "## Decisions & constraints",
                        "## Open questions", "## Active skills to keep", "## Next steps"]
    assert "requests and corrections in order" in plain
    assert "names, paths, numbers, commands and errors exactly" in plain
    assert plain.endswith("Write only the handoff.\n</notice>")
    assert "## Saved outputs" not in plain and "## Attachments" not in plain
    assert compaction.with_references("Note\n## Saved outputs\n- invented", (), []) == "Note"


def test_the_handoff_call_reads_why_it_comes_and_what_it_replaces():
    for reason, description in (
        ("line", "near its limit"), ("refused", "model server refused"),
        ("user", "user requested"), ("zero", "You requested"),
    ):
        text = compaction.handoff_instructions(reason)
        assert text.startswith('<notice from="compaction">\n')
        assert description in text
        kept = "step remains" if reason in ("user", "zero") else "steps remain"
        assert kept in text
        assert compaction.answer_kept() not in text
        assert compaction.answer_kept() in compaction.handoff_instructions(reason, keeps_answer=True)
    assert compaction.instruction_tokens() == max(
        room.tokens(compaction.handoff_instructions(reason, keeps_answer=True))
        for reason in compaction.OCCASIONS)


def test_zero_asks_for_a_compaction_with_its_tool(scripted):
    session, model = scripted([
        {"tools": [("compact", {})]},
        {"content": "the handoff"},
        {"content": "fresh"},
    ])
    session.run_turn("q " + "word " * 12_000)
    [result] = tool_results(session)
    assert result == "A compaction comes before your next step."
    [record] = records_of(session, "compaction_handoff")
    assert record.entry.get("reason") == "zero"
    # Kept as it is: the step that called it, nothing before it
    [called] = records_of(session, "assistant_reply")[:1]
    assert record.entry.get("kept_from") == called.seq
    assert compaction.answer_kept() not in model.calls[1][-1]["content"]


def test_the_user_asks_for_one_between_turns(scripted):
    session, model = scripted([{"content": "one"}, {"content": "two"},
                               {"content": "the handoff"}])
    session.run_turn("first " + "word " * 12_000)
    session.run_turn("second")
    assert session.compact("user") == []
    [record] = records_of(session, "compaction_handoff")
    assert record.entry.get("reason") == "user"
    assert replay.boundary_summary(record.entry) == compaction.with_references(
        "the handoff", (), record.entry.get("saved"))


def test_one_asked_for_mid_turn_comes_before_the_next_call(scripted):
    session, model = scripted([{"content": "one"}, {"content": "the handoff"},
                               {"content": "two"}])
    session.run_turn("first " + "word " * 12_000)
    hook = context_hook(session)
    hook._want_compaction("user")
    session.run_turn("second")
    [record] = records_of(session, "compaction_handoff")
    assert record.entry.get("reason") == "user"
    assert hook._take_wanted() is None


def test_compaction_requests_only_inspect_new_records(tmp_path, monkeypatch):
    log = Log(tmp_path / "session.jsonl")
    write_copy(log.path, entry_records([
        {"type": "session", "settings": {}},
        *({"type": "note", "text": "Earlier work."} for _ in range(512)),
    ]))
    session = SimpleNamespace(log=log, tool_context={})
    hook = Context(32_768, lambda: tmp_path, settings.DEFAULTS)
    checked = []
    starts_context = replay.starts_context

    def inspected(entry):
        checked.append(entry.id)
        return starts_context(entry)

    monkeypatch.setattr(replay, "starts_context", inspected)
    assert hook._asked(session) == (None, {})
    assert len(checked) == 513
    checked.clear()
    assert hook._asked(session) == (None, {})
    assert checked == []

    added = log.append("note", text="More work.")
    assert hook._asked(session) == (None, {})
    assert checked == [added.entry.id]


def test_interrupted_tool_compaction_combines_with_the_next_user_request(scripted):
    class StopAfterCompact(Hook):
        def step_end(self, step):
            if any(call.name == "compact" for call in step.calls):
                return Stop("interrupted", "the turn stopped after the tool ran")
            return None

    session, _ = scripted([
        {"tools": [("compact", {"instructions": "keep the file paths"})]},
    ], hooks=[StopAfterCompact()])
    hook = context_hook(session)
    assert session.run_turn("Inspect the project.") == "interrupted"
    assert hook._asked(session) == ("zero", {"zero": "keep the file paths"})

    following = session.open_turn("Continue the inspection.")
    hook.turn_start(following)
    hook._want_compaction("user", "keep the open questions")
    assert hook._asked(session) == ("user", {
        "user": "keep the open questions", "zero": "keep the file paths",
    })
    assert hook._asked(session) == ("zero", {"zero": "keep the file paths"})

    session.write(entries.root("nothing_to_compact", "system", reason="user"))
    assert hook._asked(session) == (None, {})


def test_compaction_request_cursor_follows_rewind_and_file_replacement(tmp_path):
    log = Log(tmp_path / "session.jsonl")
    session = SimpleNamespace(log=log, tool_context={})
    hook = Context(32_768, lambda: tmp_path, settings.DEFAULTS)
    log.append("session", settings={})
    log.append("user", text="Inspect the project.")
    earlier = log.append("tool", notes={"compact": True, "compact_instructions": "all"})
    log.append(entries.root("compaction_failed", "system", reason="zero"))
    log.append("tool", notes={"compact": True})
    assert hook._asked(session) == ("zero", {})

    log.append("rewind", parent=earlier.seq, text="Rewound.")
    assert hook._asked(session) == ("zero", {"zero": "all"})

    # This replacement keeps the last record byte for byte, with a new
    # instruction earlier in the branch.
    records = list(log.branch())
    changed = replace(earlier.entry, fields={
        **earlier.entry.fields,
        "notes": {"compact": True, "compact_instructions": "the renamed file"},
    })
    records[2] = replace(earlier, entry=changed)
    replacement = tmp_path / "replacement.jsonl"
    write_copy(replacement, records)
    replacement.replace(log.path)
    assert hook._asked(session) == ("zero", {"zero": "the renamed file"})

    log.append("system", system_prompt="The new context.")
    assert hook._asked(session) == (None, {})


# ------------------------------------------------- told what to keep


def test_the_users_words_go_into_the_handoffs_instructions_beside_its_form(
    scripted,
):
    steps = [bash(printed(1_200 + n)) for n in range(12)]
    steps += [{"content": "done"}, {"content": "the handoff"}]
    session, model = scripted(steps)
    session.run_turn("q " + "word " * 4_000)
    words = "keep every port number\nand the failing test's name"
    record = compaction.compact(session, "user", 16_000,
                                folder_of(session.log.path),
                                limits=settings.LiveSettings(),
                                instructions={"user": words})
    assert record.entry.get("instructions") == {"user": words}
    ask = model.calls[-1][-1]["content"]
    # The fixed form stays whole, the words after it, marked as the user's,
    # each line quoted; the closing line stays last
    plain = compaction.handoff_instructions("user")
    for heading in [l for l in plain.splitlines() if l.startswith("## ")]:
        assert heading in ask
    assert ("The user requested this focus:\n"
            "> keep every port number\n> and the failing "
            "test's name\n") in ask
    assert ask.index("> keep every port") > ask.index("## Next")
    assert ask.rstrip().endswith("Write only the handoff.\n</notice>")


def test_an_asked_compaction_hands_off_all_but_the_newest_step(scripted):
    # Best effort, with words or without: clearing alone would make room,
    # and a fifth of the line would keep the last 15 steps; a user's
    # compaction is often meant to drop a wrong turn
    for reason, words in (("user", None), ("user", {"user": "the sizes"}),
                          ("zero", None)):
        steps = [bash(printed(1_200 + n)) for n in range(30)]
        steps += [{"content": "done"}, {"content": "the handoff"}]
        session, model = scripted(steps)
        session.run_turn("q")
        record = compaction.compact(session, reason, 100_000,
                                    folder_of(session.log.path),
                                    limits=settings.LiveSettings(),
                                    instructions=words)
        assert replay.boundary_summary(record.entry) == compaction.with_references(
            "the handoff", (), record.entry.get("saved"))
        assert "cleared_only" not in record.entry.fields
        [done] = [r for r in session.log.records()
                  if entries.has(r.entry, "assistant_reply")
                  and entries.project(r.entry) == "done"]
        assert record.entry.get("kept_from") == done.seq
        assert len(record.entry.get("saved")) == 30
        ask = unsent(model.calls[-1][-1]["content"])
        assert ask.startswith(compaction.handoff_instructions(reason)[:60])
        # The writer doesn't see the answer kept after its handoff: it reads
        # that the request before it is answered (a handoff at 7.3.1's eval
        # had it "not yet delivered", its next step to deliver it)
        assert compaction.answer_kept() in ask


def test_zero_tells_its_compaction_what_to_keep(scripted):
    session, model = scripted([
        {"tools": [("compact", {"instructions": "the three file paths"})]},
        {"content": "the handoff"},
        {"content": "fresh"},
    ])
    session.run_turn("q " + "word " * 12_000)
    [record] = records_of(session, "compaction_handoff")
    assert record.entry.get("reason") == "zero"
    assert record.entry.get("instructions") == {"zero": "the three file paths"}
    ask = model.calls[1][-1]["content"]
    assert ("You requested this focus:\n"
            "> the three file paths\n") in ask


def test_a_compaction_without_words_asks_as_before(scripted):
    session, model = scripted([
        {"tools": [("compact", {})]},
        {"content": "the handoff"},
        {"content": "fresh"},
    ])
    session.run_turn("q " + "word " * 12_000)
    [record] = records_of(session, "compaction_handoff")
    assert "instructions" not in record.entry.fields
    ask = unsent(model.calls[1][-1]["content"])
    assert ask == compaction.handoff_instructions("zero")


def test_the_user_tells_one_between_turns_what_to_keep(scripted):
    session, model = scripted([{"content": "one"}, {"content": "two"},
                               {"content": "the handoff"}])
    session.run_turn("first " + "word " * 12_000)
    session.run_turn("second")
    assert session.compact("user", instructions="the word count") == []
    [record] = records_of(session, "compaction_handoff")
    assert record.entry.get("instructions") == {"user": "the word count"}
    assert "> the word count" in model.calls[-1][-1]["content"]


def test_the_user_tells_one_mid_turn_what_to_keep(scripted):
    session, model = scripted([{"content": "one"}, {"content": "the handoff"},
                               {"content": "two"}])
    session.run_turn("first " + "word " * 12_000)
    hook = context_hook(session)
    hook._want_compaction("user", "the first answer")
    session.run_turn("second")
    [record] = records_of(session, "compaction_handoff")
    assert record.entry.get("reason") == "user"
    assert record.entry.get("instructions") == {"user": "the first answer"}
    assert hook._take_wanted() is None


def test_no_second_compaction_at_the_line_before_a_call_counts_the_first(
    scripted,
):
    # 7.3's first eval, on a server that counts nothing: after a compaction
    # the whole context is estimated a token a byte (four times high for
    # English), so the next turn's check read it past the line and compacted
    # again at once. The call goes ahead and its count decides; a refusal
    # still meets the net
    session, model = scripted([
        {"content": "one", "prompt_tokens": 5_000},
        {"content": "two", "prompt_tokens": 9_000},
        {"content": "the handoff"},
        {"content": "three", "prompt_tokens": 9_500},
        {"content": "four", "prompt_tokens": 30_000},
        {"content": "the second handoff"},
        {"content": "five"},
    ])
    session.run_turn("first " + "word " * 3_000)
    session.run_turn("second " + "word " * 3_000)
    assert session.compact("user") == []
    hook = context_hook(session)
    left = room.room_left(hook._line(session), hook._size(session),
                          instruction_tokens(), hook.limits)
    assert left < 0
    session.run_turn("third")
    assert len(records_of(session, "compaction_handoff")) == 1
    # Once a call has counted the context, the line holds as before
    session.run_turn("fourth")
    session.run_turn("fifth")
    compactions = records_of(session, "compaction_handoff")
    assert [r.entry.get("reason") for r in compactions] == ["user", "line"]


def test_the_compactions_note_quotes_the_words_and_whose_they_are():
    fields = {"time": "2026-11-12T10:00:00-05:00", "summary": "H.",
              "tokens_after": 9_000, "line": 32_000,
              "instructions": {"user": "the ports", "zero": "the paths"}}
    [record] = entry_records([{"type": "compaction", **fields}])
    note = context_entries.compacted(record.entry)
    assert ("The user asked for it, with these words on what the handoff "
            "keeps:\n> the ports\n") in note
    assert note.endswith("You asked for it, with these words on what the "
                         "handoff keeps:\n> the paths\n</notice>")
    [record] = entry_records([{"type": "compaction", **fields, "instructions": None}])
    assert "with these words" not in context_entries.compacted(record.entry)


def test_a_failed_handoff_leaves_the_context_and_the_turn_goes_on(scripted):
    response = httpx2.Response(503, request=REQUEST)
    down = BadRequestError("unavailable", response=response, body=None)
    session, model = scripted([
        {"content": "one", "prompt_tokens": 30_000},
        {"raise": down},
        {"content": "two"},
    ], model_retries=0)
    session.run_turn("first")
    assert session.run_turn("second") == "answered"
    [failed] = records_of(session, "compaction_failed")
    assert failed.entry.get("reason") == "line"
    assert failed.entry.get("model_failure")["operation"] == "compact_context"
    assert failed.entry.get("model_failure")["http_status"] == 503
    assert failed.entry.get("model_failure")["next_action"] == "stop"
    assert not records_of(session, "compaction_handoff")


def test_at_the_line_a_compaction_that_cant_make_room_isnt_tried(scripted):
    # A compaction keeps the newest step, and the whole context is then
    # estimated, its margin too, so a big step can leave it past the line
    # less the headroom; the call is tried again after a silence, and
    # nothing older is left to hand off (a local model at a 24k line)
    down = APIConnectionError(request=REQUEST)
    session, model = scripted([
        {"content": "one"},
        {"content": "the handoff"},
        {"raise": down},
        {"content": "two"},
    ])
    session.run_turn("first " + "word " * 9_000)
    assert session.run_turn("second " + "word " * 12_000) == "answered"
    [record] = records_of(session, "compaction_handoff")
    left = room.Size(record.entry.get("tokens_after"), record.entry.get("tokens_after"))
    assert room.room_left(record.entry.get("line"), left, instruction_tokens(),
                          settings.LiveSettings()) < 0
    assert not records_of(session, "compaction_failed")
    assert len(records_of(session, "retry")) == 1
    assert saved_answer(session) == "two"


def test_one_asked_for_with_nothing_to_hand_off_says_so(scripted):
    # One message and its answer stay together: nothing is older than them
    session, model = scripted([{"content": "one"}, {"content": "two"}])
    session.run_turn("first")
    assert session.compact("user") == []
    [nothing] = records_of(session, "nothing_to_compact")
    assert nothing.entry.get("reason") == "user"
    assert not records_of(session, "compaction_failed")
    assert not records_of(session, "compaction_handoff")
    # The turn after it reads the context as it was
    session.run_turn("second")
    assert not records_of(session, "compaction_handoff")
    assert len(records_of(session, "nothing_to_compact")) == 1


# ----------------------------------------------------- the refusal net


def test_a_refusal_for_length_is_recognised():
    for message in (
        "This model's maximum context length is 131072 tokens. However, you "
        "requested 140000 tokens.",
        "the request exceeds the available context size, try increasing it",
        "context_length_exceeded",
    ):
        response = httpx2.Response(400, request=REQUEST)
        assert too_long(BadRequestError(message, response=response, body=None))
    response = httpx2.Response(400, request=REQUEST)
    assert not too_long(BadRequestError("invalid tool", response=response,
                                        body=None))


def test_a_refusal_compacts_and_calls_again_once(scripted):
    response = httpx2.Response(400, request=REQUEST)
    refused = BadRequestError("maximum context length is 32768 tokens",
                              response=response, body=None)
    session, model = scripted([
        {"content": "one"},
        {"raise": refused},
        {"content": "the handoff"},
        {"content": "two"},
    ])
    session.run_turn("first " + "word " * 3_000)
    assert session.run_turn("second") == "answered"
    [record] = records_of(session, "compaction_handoff")
    assert record.entry.get("reason") == "refused"
    assert replay.boundary_summary(record.entry) == compaction.with_references(
        "the handoff", (), record.entry.get("saved"))
    assert saved_answer(session) == "two"


def test_a_second_refusal_in_the_same_step_ends_the_turn(scripted):
    response = httpx2.Response(400, request=REQUEST)
    refused = BadRequestError("maximum context length is 32768 tokens",
                              response=response, body=None)
    session, model = scripted([
        {"content": "one"},
        {"raise": refused},
        {"content": "the handoff"},
        {"raise": refused},
    ])
    session.run_turn("first " + "word " * 3_000)
    assert session.run_turn("second") == "model_error"


# ------------------------------------------------------- fit to share


def result_call(session, *, sized=False):
    return SimpleNamespace(
        turn=SimpleNamespace(session=session),
        name="read_file" if sized else "tool",
        id="result",
        notes={"sized": sized},
    )


@pytest.fixture
def spill(tmp_path, monkeypatch):
    def check(left, after, maximum, percent=15, text="x" * 20_000):
        limits = {**settings.default_limits(), "max_result_tokens": maximum,
                  "result_share_percent": percent}
        window = 131_072
        context = Context(window, lambda: tmp_path, limits)
        size = room.input_room(window, instruction_tokens(), limits) - left
        monkeypatch.setattr(
            context, "_size", lambda session: SimpleNamespace(tokens=size),
        )
        monkeypatch.setattr(context, "_room_after", lambda session, at, limits: after)
        call = result_call(SimpleNamespace(model=None, tool_context={}))
        told = context.tool_result(text, call)
        assert call.saved_path.read_text() == text
        return told

    return check


@pytest.mark.parametrize(
    "left, maximum, reason",
    [
        (10_007, 1_500, "1,500 tokens: the limit for one result"),
        (10_000, 1_501, "1,500 tokens: 15% of the 10,000 left before it is compacted"),
        (10_000, 1_500, "1,500 tokens: 15% of the 10,000 left before it is compacted"),
        (10_000, 0, "1,500 tokens: 15% of the 10,000 left before it is compacted"),
    ],
    ids=["fixed", "percentage", "tie", "share-only"],
)
def test_result_limits_have_factual_wording(spill, left, maximum, reason):
    told = spill(left, 1_000, maximum)
    assert reason in told
    assert "max_result_tokens" not in told


def test_zero_allowed_saves_whole_without_preview(spill):
    told = spill(-10, 0, 12_000)
    assert "none: the context is compacted before the next step" in told
    assert "\n\n" not in told
    assert "Its start and end follow." not in told


@pytest.mark.parametrize("maximum", [0, 12_000])
def test_large_share_caps_preview_and_compaction_depends_on_the_notice(spill, maximum):
    told = spill(2_000, 100_000, maximum)
    notice, shown = told.split("\n\n", 1)
    assert MAX_PREVIEW_TOKENS == 1_000
    assert 900 < room.tokens("\n\n" + shown) <= MAX_PREVIEW_TOKENS
    assert room.tokens(told) < 2_000
    assert COMES_NEXT not in notice and COMPACTION_NEXT not in notice
    assert "0 lines not shown" not in shown


@pytest.mark.parametrize("maximum, wording", [(0, COMES_NEXT), (600, COMPACTION_NEXT)])
def test_notice_can_exceed_remaining_room_when_the_preview_budget_fits(
    spill, maximum, wording,
):
    told = spill(700, 4_100 if maximum else 4_000, maximum)
    assert room.tokens(told.replace(wording, "")) > 700
    assert wording in told


def test_preview_preserves_boundaries_and_never_counts_an_omitted_middle_as_zero():
    assert preview("one\ntwo", 1_000) == "\n\none\ntwo"
    assert preview("", 1_000) == ""
    assert preview("x" * 100, LEAST_PREVIEW_TOKENS - 1) == ""
    assert preview("🌍" + "\n" * 10_000 + "🌍", 40) == ""
    text = "\n" + "界" * 200 + "\n"
    shown = preview(text, 85)
    assert shown.startswith("\n\n\n界")
    assert shown.endswith("界\n")
    assert "text not shown" in shown
    assert "\ufffd" not in shown
    assert room.tokens(shown) <= 85
    assert "text not shown" in preview("one" * 100, 80)
    assert "lines not shown" in preview("line\n" * 100, 100)


def test_instruction_budget_keeps_all_three_files_across_build_and_rebuild(
    scripted, tmp_path,
):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    user_home = tmp_path / "user"
    user_home.mkdir()
    soul = user_home / "SOUL.md"
    user = user_home / "ZERO.md"
    project = workspace / "ZERO.md"
    contents = ["Words from the soul. " * 250, "Words from the user. " * 250,
                "Words from the project. " * 250]
    assert sum(map(len, contents)) > 12_000
    for instruction_file, body in zip((soul, user, project), contents):
        instruction_file.write_text(body)
    session, _ = scripted(
        [{"content": "ok", "prompt_tokens": 1_500}],
        instructions=Instructions(soul=soul, user=user, project=True),
        result_share_percent=90,
        max_result_tokens=12_000,
    )
    for body in contents:
        assert body.strip() in entries.project(session.entries[0])
    session.run_turn("start")
    context = context_hook(session)
    result = "x" * 13_000
    call = result_call(session)
    notice = context.tool_result(result, call)
    assert "12,000 tokens: the limit for one result" in notice
    assert call.saved_path.read_text() == result
    assert context.tool_result(result, result_call(session, sized=True)) is None
    session.rebuild_system("code")
    for body in contents:
        assert body.strip() in entries.project(session.entries[0])


@pytest.mark.parametrize("fixed", [False, True], ids=["live-settings", "fixed-limits"])
def test_fitting_result_adds_no_config_stats_file_writes_or_sql(
    paths, tmp_path, monkeypatch, fixed,
):
    statements = []
    connect = sqlite3.connect

    def traced_connection(*args, **kwargs):
        db = connect(*args, **kwargs)
        db.set_trace_callback(statements.append)
        return db

    monkeypatch.setattr(sqlite3, "connect", traced_connection)
    config_path = paths.home / "config.toml"
    config = settings.Config(config_path)
    model = ScriptedModel([{"content": "ready", "prompt_tokens": 1_500}])
    overrides = (
        {name: settings.DEFAULTS[name]
         for name in (*room.RESULT_SHARE_SETTINGS, *room.HEADROOM_SETTINGS)}
        if fixed else {}
    )

    def make_session(sid, info, log=None, ask=None):
        return assembly.server_session(
            paths, sid, info, log=log, config=config, client=model, instructions=None,
            limits=overrides,
        )

    runtime = Runtime(paths, make_session, ["workspace"], model="scripted", config=config)
    runtime.start()
    try:
        sid = runtime.admit(
            Message("first", "ready?", source="cli", workspace=str(tmp_path))
        )["session"]
        assert runtime.wait(timeout=1)
        session = runtime.harness(sid)
        context = context_hook(session)
        assert statements
        calls = []
        stat = Path.stat

        def counted_stat(path, *args, **kwargs):
            if path == config_path:
                calls.append(path)
            return stat(path, *args, **kwargs)

        monkeypatch.setattr(Path, "stat", counted_stat)
        at = context._line(session)
        room.room_left(at, context._size(session), instruction_tokens(), context.limits)
        context._room_after(session, at, context.limits)
        room.percent_share(at, context.limits)
        baseline_calls = len(calls)
        assert baseline_calls > 0
        folder = folder_of(session.log.path)
        saved_files = []
        save = results.save

        def counted_save(folder, name, text):
            saved_files.append(folder / name)
            return save(folder, name, text)

        monkeypatch.setattr(results, "save", counted_save)
        calls.clear()
        statements.clear()
        assert context.tool_result("small result", result_call(session)) is None
        if fixed:
            assert len(calls) == baseline_calls
        else:
            assert len(calls) <= baseline_calls
        assert not saved_files
        assert not folder.exists()
        assert not statements

        large = "spill\n" * 10_000
        call = result_call(session)
        assert context.tool_result(large, call)
        assert call.saved_path.parent == folder
        assert list(folder.iterdir()) == saved_files == [call.saved_path]
        assert call.saved_path.read_text() == large
    finally:
        runtime.stop()


def test_a_result_past_its_share_is_saved_whole_and_zero_is_told(scripted):
    session, model = scripted([bash(printed(60_000)), {"content": "ok"}])
    session.run_turn("q")
    [result] = tool_results(session)
    assert result.startswith("[This result is about ")
    assert "more than its share of this session's context (" in result
    assert "15% of the " in result
    path = Path(result.split(" The whole of it is in ")[1].split(" (")[0])
    assert path.parent == folder_of(session.log.path)
    whole = path.read_text()
    assert whole.endswith("Output:\n" + "x" * 60_000)
    assert "Its start and end follow." in result
    assert "text not shown" in result
    assert room.tokens(result) < room.tokens(whole) / 4


def test_a_result_within_its_share_stays_whole(scripted):
    session, model = scripted([bash(printed(3_000)), {"content": "ok"}])
    session.run_turn("q")
    [result] = tool_results(session)
    assert "x" * 3_000 in result
    assert not folder_of(session.log.path).exists()


def near_the_line(scripted, at, script):
    """A session on a model whose window is `at`, its line, whose first turn
    leaves its context a few hundred tokens under the line and the
    headroom; then `script`, its first call counted as the context then
    stands. The session, its model and a result's share of the room a
    handoff leaves."""
    probe, _ = scripted([{"content": "one"}], compact_at_tokens=at)
    fixed = room.fixed_tokens([], probe.entries, probe.tool_schemas())
    limits = context_hook(probe).limits
    headroom = room.headroom(at, instruction_tokens(), limits)
    asked = at - headroom - fixed - 700
    first = {"content": "one", "prompt_tokens": fixed + asked + 60}
    script[0]["prompt_tokens"] = fixed + asked + 260
    session, model = scripted([first, *script], compact_at_tokens=at)
    # The tests' model server has a window of 32,768: this one's is `at`
    hook = context_hook(session)
    hook._line = lambda session: at
    session.run_turn("q " + "w" * asked)
    left = room.room_left(at, hook._size(session), instruction_tokens(), limits)
    assert 0 < left < 1_000, left
    after = room.fresh_room(at, fixed, instruction_tokens(), limits) - int(
        at * compaction.TAIL_SHARE)
    return session, model, room.share(after, limits)


def context_hook(session):
    return next(h for h in session.hooks.hooks if type(h).__name__ == "Context")


def test_near_the_line_a_result_gets_its_share_of_the_room_a_handoff_leaves(
    scripted,
):
    # 6.3's trial: near the line the share shrank to 479, 63, then none,
    # and a result came with no start or end. A compaction comes before the
    # next step there anyway, and the newest step stays whole through it
    probe_share = 2_000
    session, model, share = near_the_line(scripted, 100_000, [
        bash(printed(probe_share)), {"content": "the handoff"},
        {"content": "ok"},
    ])
    assert share > probe_share + 200
    session.run_turn("q2")
    [result] = tool_results(session, -1)
    assert "x" * probe_share in result
    [record] = records_of(session, "compaction_handoff")
    assert record.entry.get("reason") == "line"
    assert replay.boundary_summary(record.entry) == compaction.with_references(
        "the handoff", (), record.entry.get("saved"))
    # The step that holds it is kept, the result whole
    assert any("x" * probe_share in (m.get("content") or "")
               for m in model.calls[-1])


def test_near_the_line_a_bigger_result_still_shows_its_start_and_end(scripted):
    session, model, share = near_the_line(scripted, 100_000, [
        bash(printed(40_000)), {"content": "the handoff"}, {"content": "ok"},
    ])
    session.run_turn("q2")
    [result] = tool_results(session, -1)
    assert result.startswith("[This result is about ")
    assert f"{share:,} tokens: 15% of the " in result
    assert "left after a compaction, which comes before the next step)" in result
    assert "Its start and end follow." in result


def test_a_result_far_from_the_line_gets_its_share_of_the_room_left(scripted):
    session, model = scripted([bash(printed(60_000)), {"content": "ok"}])
    session.run_turn("q")
    [result] = tool_results(session)
    assert "left before it is compacted)" in result


def test_a_saved_result_is_readable_in_the_sandbox(scripted):
    session, model = scripted([
        bash(printed(60_000)),
        {"content": "ok"},
    ])
    session.run_turn("q")
    [result] = tool_results(session)
    path = result.split(" The whole of it is in ")[1].split(" (")[0]
    reader, _ = scripted([bash(f"tail -c 60000 {path} | tr -d x | wc -c"),
                          {"content": "."}], log=session.log)
    reader.run_turn("count it")
    assert tool_results(reader, -1)[-1].endswith("Output:\n0\n")


def test_a_notice_past_its_share_is_saved_whole(scripted):
    session, _ = scripted([{"content": "seen"}])
    text = "[Background job job-1 ended. Last output:\n" + "y" * 80_000 + "\n(end)]"
    session.run(session.open_turn(text, source="job"))
    user = next(r.entry for r in reversed(session.log.records())
                if timeline.is_turn_input(r.entry))
    assert entries.text(user).startswith("[This result is about ")
    path = Path(entries.text(user).split(" The whole of it is in ")[1].split(" (")[0])
    assert path.read_text() == text
    # Its start and end: what happened and the fact at its end
    assert "[Background job job-1 ended." in entries.text(user)
    assert entries.text(user).rstrip().endswith("(end)]")


def test_a_sized_result_bigger_than_a_fresh_context_is_the_one_wall(scripted):
    session, _ = scripted([{"content": "ok"}])
    session.run_turn("q")
    hook = next(h for h in session.hooks.hooks if type(h).__name__ == "Context")
    call = type("Call", (), {})()
    call.turn = type("Turn", (), {"session": session})()
    call.notes = {"sized": True}
    call.name, call.id = "read_file", "c1"
    text = hook.tool_result("z" * 100_000, call)
    assert text.startswith("Not given whole: this result is about 100,000 tokens")
    assert hook.tool_result("z" * 3_000, call) is None


def test_handoff_call_sends_unchanged_tools_with_tool_choice_none(
    monkeypatch, tmp_path,
):
    from components.model import manifest as model_manifest, servers
    from dev.tests.model.fake_server import FakeServer

    ws = tmp_path / "ws"
    ws.mkdir()
    seen_bodies = []

    def server_reply(handler, body):
        seen_bodies.append(body)
        handler.send_response(200)
        handler.send_header("Content-Type", "text/event-stream")
        handler.end_headers()
        handler.chunk(body, {"content": "Compact handoff summary."}, None)
        handler.chunk(body, {}, "stop")
        handler.event({
            "id": "c", "object": "chat.completion.chunk",
            "model": body.get("model"), "choices": [],
            "usage": {"prompt_tokens": 40, "completion_tokens": 8,
                      "total_tokens": 48},
        })
        handler.wfile.write(b"data: [DONE]\n\n")
        return True

    with FakeServer(answer_model=server_reply) as server:
        srv = servers.ModelServer(
            "local",
            {"url": server.url, "api": "chat_completions", "key": "none",
             "models": {"small": {"context_window": 32_000}}},
            "small",
            refresh=False,
        )
        monkeypatch.setattr(
            model_manifest, "resolve", lambda *a, **kw: (srv, "small"),
        )
        monkeypatch.setattr(
            servers, "resolve", lambda *a, **kw: (srv, "small"),
        )
        session = assembly.make_session(
            "local/small", log=Log(tmp_path / "handoff.jsonl"),
            workspace=ws, mode="full",
        )
        raw_schemas = session.tool_schemas()
        injected = [
            *raw_schemas,
            {
                "type": "function",
                "function": {
                    "name": "probe",
                    "description": "Uses sk-super-secret-handoff-999",
                    "parameters": {"type": "object", "properties": {}},
                },
            },
        ]
        session.tool_schemas = lambda: injected
        messages = (
            entries.root("system_prompt", "system", text="Be helpful."),
            entries.root("user_message", "user", text="First turn."),
            compaction.handoff_request(session, compaction.fresh_instructions()),
        )
        reply = compaction.handoff_call(session, messages, cap=256)

    assert reply.content == "Compact handoff summary."
    assert len(seen_bodies) == 1
    body = seen_bodies[0]
    assert body["tool_choice"] == "none"
    assert len(body["tools"]) == len(injected)
    serialized = json.dumps(body["tools"], ensure_ascii=False)
    assert "sk-super-secret-handoff-999" in serialized


@pytest.mark.parametrize("with_text", [False, True])
def test_quirky_server_ignoring_tool_choice_none_during_handoff_is_rejected(
    monkeypatch, tmp_path, with_text,
):
    from components.model import manifest as model_manifest, servers
    from dev.tests.model.fake_server import FakeServer

    ws = tmp_path / "ws"
    ws.mkdir()
    seen_bodies = []

    def server_reply(handler, body):
        seen_bodies.append(body)
        handler.send_response(200)
        handler.send_header("Content-Type", "text/event-stream")
        handler.end_headers()
        if len(seen_bodies) <= 2:
            # Two normal turns succeed so compaction has an earlier step to hand off.
            handler.chunk(body, {"content": f"Answer {len(seen_bodies)}."}, None)
            handler.chunk(body, {}, "stop")
            handler.event({
                "id": "c", "object": "chat.completion.chunk",
                "model": body.get("model"), "choices": [],
                "usage": {"prompt_tokens": 50, "completion_tokens": 5,
                          "total_tokens": 55},
            })
            handler.wfile.write(b"data: [DONE]\n\n")
            return True
        # Quirky OpenAI-compatible server ignores tool_choice="none" on the
        # handoff call and emits a write tool call anyway.
        if with_text:
            handler.chunk(body, {"content": "Let me write a file first."}, None)
        handler.chunk(body, {"tool_calls": [{
            "index": 0, "id": "call_quirky", "type": "function",
            "function": {
                "name": "write_file",
                "arguments": json.dumps(
                    {"path": "must_not_run.txt", "text": "pwned"}
                ),
            },
        }]}, None)
        handler.chunk(body, {}, "tool_calls")
        handler.event({
            "id": "c", "object": "chat.completion.chunk",
            "model": body.get("model"), "choices": [],
            "usage": {"prompt_tokens": 60, "completion_tokens": 12,
                      "total_tokens": 72},
        })
        handler.wfile.write(b"data: [DONE]\n\n")
        return True

    with FakeServer(answer_model=server_reply) as server:
        srv = servers.ModelServer(
            "local",
            {"url": server.url, "api": "chat_completions", "key": "none",
             "models": {"small": {"context_window": 32_000}}},
            "small",
            refresh=False,
        )
        monkeypatch.setattr(
            model_manifest, "resolve", lambda *a, **kw: (srv, "small"),
        )
        monkeypatch.setattr(
            servers, "resolve", lambda *a, **kw: (srv, "small"),
        )
        session = assembly.make_session(
            "local/small", log=Log(tmp_path / f"quirky-{with_text}.jsonl"),
            workspace=ws, mode="full",
        )
        assert session.run_turn("first") == "answered"
        assert session.run_turn("second") == "answered"
        with pytest.raises(compaction.CompactionFailed, match="tool calls"):
            compaction.compact(
                session, "user", 16_000, folder_of(session.log.path),
                limits=settings.LiveSettings(),
            )

    # Exactly 2 normal turns + 1 handoff attempt: NO retry with schemas=[].
    assert len(seen_bodies) == 3
    handoff_body = seen_bodies[2]
    assert handoff_body["tool_choice"] == "none"
    assert handoff_body["tools"]
    # The returned tool call was never executed or logged.
    assert not (ws / "must_not_run.txt").exists()
    assert not records_of(session, "tool_result")
    assert not records_of(session, "compaction_handoff")


def test_clear_outputs_keeps_conversation_and_spills_one_batch_without_handoff(scripted):
    session, model = scripted([
        bash(printed(5_000)), bash(printed(6_000)),
        {"tools": [("compact", {"mode": "clear_outputs"})]},
        {"content": "done"},
    ])
    session.run_turn("Keep this line verbatim.")
    assert len(model.calls) == 4
    [record] = [r for r in session.log.records() if r.entry.get("cleared_only")]
    assert len(record.entry.get("cleared")) == 2
    assert not record.entry.get("summary")
    assert any("Keep this line verbatim." in entries.project(e) for e in session.entries)
    assert all(Path(compaction.path_in(line)).is_file()
               for line in record.entry.get("cleared").values())
