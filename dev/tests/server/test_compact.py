"""The user's compaction through the server (`session/compact`) and the
context's meter its clients show: the server works it out from the log,
sends it to a session's watchers as calls and compactions come, and the
CLI and TUI say it in a few words."""

import time

import pytest
from helpers import entry_records, turn_running, unsent

from apps.tui import controller
from client import render
from components.context import compaction
from components.model.apis import chat_completions, google_interactions, responses
from core import entries, replay, timeline
from core.llm import check_tool_results
from server import runtime as rt
from server.runtime import Refused
from sessions.log import Log
from dev.evalkit.scripted import ScriptedModel

# 15,000 tokens, a token a byte
LONG = "x" * 15_000


def send(runtime, text, session=None, **fields):
    fields.setdefault("source", "cli")
    return runtime.admit(rt.Message(f"id-{time.monotonic_ns()}", text, session,
                                    **fields))


def run_until_idle(runtime):
    """Start the runtime once, then wait for it to rest."""
    if not runtime.started:
        runtime.start()
    assert runtime.wait(timeout=10), "the runtime didn't go idle"


def records_of(paths, sid, kind):
    log = Log(paths.sessions / f"{sid}.jsonl").records()
    return [r for r in log if entries.has(r.entry, kind)]


# ------------------------------------------------------ session/compact


def test_a_resting_session_compacts_at_once_and_its_watchers_see_it(
    make_runtime, paths,
):
    model = ScriptedModel([
        {"content": LONG, "prompt_tokens": 2_000, "completion_tokens": 15_000},
        {"content": "two", "prompt_tokens": 17_100},
        {"content": "## The user's requests: q"},
    ])
    runtime = make_runtime({"q": model})
    sid = send(runtime, "q")["session"]
    run_until_idle(runtime)
    send(runtime, "again", session=sid)
    run_until_idle(runtime)
    token, watcher = runtime.subscribe(sid)
    assert runtime.services["context"].compact(sid) == {"compacting": "now"}
    assert runtime.wait(timeout=10)
    [record] = records_of(paths, sid, "compaction_handoff")
    assert record.entry.get("reason") == "user"
    assert replay.boundary_summary(record.entry) == "## The user's requests: q"
    events = watcher.take(1)
    assert {"record": record} in events
    meter = next(e["context"] for e in events if "context" in e)
    assert meter["tokens"] == record.entry.get("tokens_after")
    assert meter["line"] == 65_536 and meter["cached_share"] is None
    runtime.unsubscribe(sid, token)
    # The next turn reads the handoff
    model.script.append({"content": "three"})
    send(runtime, "and now?", session=sid)
    run_until_idle(runtime)
    assert model.calls[-1][1]["content"].endswith("## The user's requests: q")
    assert unsent(model.calls[-1][-1]["content"]) == "and now?"


def test_a_running_turn_compacts_before_its_next_step(make_runtime, paths):
    runtime = make_runtime({"q": ScriptedModel([{"content": "one"}])})
    sid = send(runtime, "q")["session"]
    run_until_idle(runtime)
    session = runtime.harness(sid)
    with turn_running(runtime, sid):
        assert runtime.services["context"].compact(sid) == {
            "compacting": "before_next_step",
        }
    assert session.tool_context["take_wanted_compaction"]() == ("user", None)


def test_the_users_words_reach_a_compaction_now_or_before_the_next_step(
    make_runtime, paths,
):
    model = ScriptedModel([
        {"content": LONG, "prompt_tokens": 2_000, "completion_tokens": 15_000},
        {"content": "two", "prompt_tokens": 17_100},
        {"content": "## The user's requests: q"},
    ])
    runtime = make_runtime({"q": model})
    sid = send(runtime, "q")["session"]
    run_until_idle(runtime)
    send(runtime, "again", session=sid)
    run_until_idle(runtime)
    assert runtime.services["context"].compact(sid, "keep q") == {"compacting": "now"}
    assert runtime.wait(timeout=10)
    [record] = records_of(paths, sid, "compaction_handoff")
    assert record.entry.get("instructions") == {"user": "keep q"}
    assert "> keep q" in model.calls[-1][-1]["content"]
    session = runtime.harness(sid)
    with turn_running(runtime, sid):
        runtime.services["context"].compact(sid, "keep two")
    assert session.tool_context["take_wanted_compaction"]() == ("user", "keep two")


def test_blank_words_are_none(make_runtime):
    runtime = make_runtime({"q": ScriptedModel([{"content": "one"}])})
    sid = send(runtime, "q")["session"]
    run_until_idle(runtime)
    session = runtime.harness(sid)
    with turn_running(runtime, sid):
        runtime.services["context"].compact(sid, "  \n ")
    assert session.tool_context["take_wanted_compaction"]() == ("user", None)


def test_stale_mid_turn_request_is_cleared_by_idle_or_round_compaction(
    make_runtime, paths,
):
    model = ScriptedModel([
        {"content": LONG, "prompt_tokens": 2_000, "completion_tokens": 15_000},
        {"content": "two", "prompt_tokens": 17_100},
        {"content": "## The user's requests: q"},
        {"content": "three"},
    ])
    runtime = make_runtime({"q": model})
    sid = send(runtime, "q")["session"]
    run_until_idle(runtime)
    send(runtime, "again", session=sid)
    run_until_idle(runtime)
    # Simulate a request arriving after the final step's before_model.
    runtime.services["context"].want_compaction(sid, "user", "stale")
    assert runtime.services["context"].compact(sid) == {"compacting": "now"}
    assert runtime.wait(timeout=10)
    assert runtime.services["context"].take_wanted(sid) is None
    # Next turn must not trigger a second unwanted compaction.
    send(runtime, "next", session=sid)
    run_until_idle(runtime)
    assert len(records_of(paths, sid, "compaction_handoff")) == 1
    # Also cleared when a fresh round compaction runs directly on the session.
    runtime.services["context"].want_compaction(sid, "user", "stale-round")
    session = runtime.harness(sid)
    session.compact("round", handoff="round summary", fresh=True)
    assert runtime.services["context"].take_wanted(sid) is None


def test_a_compaction_needs_a_session_with_a_conversation(make_runtime):
    runtime = make_runtime({})
    with pytest.raises(Refused, match="no session"):
        runtime.services["context"].compact("nope")


def test_nothing_to_hand_off_is_said_plainly(make_runtime, paths):
    # One turn: a message and its answer stay together, so there is
    # nothing before them to hand off
    runtime = make_runtime({"q": ScriptedModel([{"content": "one"}])})
    sid = send(runtime, "q")["session"]
    run_until_idle(runtime)
    token, watcher = runtime.subscribe(sid)
    runtime.services["context"].compact(sid)
    assert runtime.wait(timeout=10)
    [nothing] = records_of(paths, sid, "nothing_to_compact")
    assert nothing.entry.get("reason") == "user"
    assert not records_of(paths, sid, "compaction_failed")
    assert {"record": nothing} in watcher.take(1)
    runtime.unsubscribe(sid, token)


@pytest.mark.parametrize("rewind", [False, True], ids=["follow-up", "rewind"])
def test_two_compactions_after_a_deferred_tool_result(scripted, monkeypatch, rewind):
    session, model = scripted(
        [{"content": LONG, "tools": [("wait", {"wait_seconds": 0})]}],
        compact_at_tokens=32_000,
    )
    session.model.server.request_context_window = 65_536

    append = session.log.append

    def fail_tool_write(kind, /, **fields):
        if kind == "tool":
            raise RuntimeError("could not save tool result")
        return append(kind, **fields)

    with monkeypatch.context() as patch:
        patch.setattr(session.log, "append", fail_tool_write)
        with pytest.raises(RuntimeError, match="could not save tool result"):
            session.run_turn("Turn 1.")
    first_end = session.log.branch()[-1]
    assert first_end.entry.get("outcome") == "crashed"
    assert first_end.entry.get("unresolved_calls")
    first_user, = [r for r in session.log.branch() if entries.has(r.entry, "user_message")]

    def check_history(conversation):
        check_tool_results(conversation)
        chat_completions.messages(conversation)
        responses.items(conversation)
        google_interactions.input_steps(conversation)

    def finish_turn(question):
        model.script.append({"content": f"Answered {question}"})
        turn = session.open_turn(question)
        user = session.log.branch()[-1]
        assert session.run(turn) == "answered"
        check_history(session.entries)
        return user

    second_user = finish_turn("Turn 2.")
    raw_branch = session.log.branch()
    saved, = [r for r in raw_branch if entries.has(r.entry, "tool_result")]
    assert second_user.seq < saved.seq
    assert entries.linked_to(saved.entry, replay.RECONCILES) == first_end.entry.id

    handoffs = []
    handoff_call = compaction.handoff_call

    def check_handoff(session, messages, *args, **kwargs):
        check_history(messages)
        handoffs.append(messages)
        return handoff_call(session, messages, *args, **kwargs)

    monkeypatch.setattr(compaction, "handoff_call", check_handoff)

    def compact_to(user, reason="user"):
        history = session.entries
        start = next(i for i, entry in enumerate(history) if entry.id == user.entry.id)
        handoff_count = len(handoffs)
        model.script.append({"content": f"Handoff {handoff_count + 1}."})
        assert session.compact(reason) == []
        boundary = session.log.branch()[-1].entry
        assert entries.has(boundary, "compaction_handoff")
        assert boundary.get("kept_from") == user.seq
        assert len(handoffs) == handoff_count + 1
        assert handoffs[-1][:-1] == history[:start]
        assert session.entries == replay.replay(session.log.records())
        check_history(session.entries)

    if rewind:
        session.rewind(second_user.seq)
        assert saved not in session.log.branch()
        third_user = finish_turn("Turn 3.")
        finish_turn("Turn 4.")
        fifth_user = finish_turn("Turn 5.")
        body = replay.in_context(session.log.branch())
        cuts = {body[i].seq for i in compaction.cut_points(body)}
        assert {third_user.seq, fifth_user.seq} <= cuts
        # The line's tail budget keeps Turns 3–5 for the first handoff.
        compact_to(third_user, reason="line")
    else:
        second_reply, = [r for r in raw_branch if r.seq > second_user.seq
                         and entries.has(r.entry, "assistant_reply")]
        for body in (raw_branch, replay.in_context(raw_branch)):
            cuts = {body[i].seq for i in compaction.cut_points(body)}
            assert second_user.seq in cuts
            assert second_reply.seq not in cuts
        assert saved not in replay.in_context(raw_branch)
        compact_to(second_user)
        assert saved not in replay.in_context(session.log.branch())

    first_handoff, = handoffs
    assert [entry.id for entry in first_handoff if entries.has(entry, "user_message")] == [
        first_user.entry.id,
    ]
    result_index, = [i for i, entry in enumerate(first_handoff)
                     if entries.has(entry, "tool_result")]
    output = first_handoff[result_index]
    call, = entries.tool_calls(first_handoff[result_index - 1])
    assert output.id == saved.entry.id and output.get("result") == replay.UNKNOWN
    assert entries.linked_to(output, "answers") == entries.call_id(call)
    wire = model.calls[-1]
    assert sum(m["role"] == "user" and unsent(m["content"]) == "Turn 1." for m in wire) == 1
    assert [(m["tool_call_id"], m["content"]) for m in wire if m["role"] == "tool"] == [
        (entries.call_id(call), replay.UNKNOWN),
    ]
    assert all(entry.id != output.id for entry in session.entries)

    compact_to(fifth_user if rewind else finish_turn("Turn 3."))
    finish_turn("After compaction.")
    assert [r for r in session.log.records() if entries.has(r.entry, "tool_result")] == [saved]
    assert model.done


@pytest.mark.parametrize("rewind", [False, True], ids=["follow-up", "rewind"])
def test_compaction_drops_a_cleared_result_with_its_owning_turn(scripted, tmp_path, rewind):
    session, model = scripted([{"content": "Second answer."}])
    session.model.server.context_window = 65_536
    session.open_turn("First question.")
    call = entries.Entry(
        "tools/call", id="interrupted-call", fields={"name": "wait", "arguments": "{}"},
    )
    session.write("assistant", step=1, entries=(call,))
    result = "The call did not start. " * 100
    session.write("turn_end", outcome="crashed", unresolved_calls=[
        {"call": call.id, "closed": "not_started", "result": result},
    ])
    session.restore_entries(session.log.branch())
    follow_up = session.open_turn("Second question.")
    user = session.log.branch()[-1]
    assert session.run(follow_up) == "answered"
    saved, = [r for r in session.log.branch() if entries.has(r.entry, "tool_result")]
    assert saved.seq > user.seq
    if rewind:
        session.rewind(user.seq)
        assert saved not in session.log.branch()
        model.script.append({"content": "Third answer."})
        follow_up = session.open_turn("Third question.")
        user = session.log.branch()[-1]
        assert session.run(follow_up) == "answered"

    model.script.append({"content": "Handoff."})
    boundary = compaction.compact(
        session, "user", 32_000, tmp_path, limits=session.tool_context["limits"],
    )
    line, = boundary.entry.get("saved")
    assert (tmp_path / f"{saved.seq}-wait.txt").read_text() == result
    assert compaction.path_in(line).endswith(f"/{saved.seq}-wait.txt")
    assert boundary.entry.get("kept_from") == user.seq
    assert boundary.entry.get("cleared") == {}
    assert model.done


@pytest.mark.parametrize("target", ["entry-id", "wire-id"])
def test_a_kept_reply_can_close_pending_calls_at_the_turn_end(target):
    call = entries.Entry(
        "tools/call", id="entry-id",
        fields={"call_id": "wire-id", "name": "wait", "arguments": "{}"},
    )
    body = entry_records([
        {"type": "assistant", "step": 1, "entries": (call,)},
        {"type": "turn_end", "outcome": "crashed", "unresolved_calls": [
            {"call": target, "closed": "unknown"},
        ]},
        {"type": "user", "text": "Next question."},
        {"type": "assistant", "message": {"content": "Next answer."}},
        {"type": "turn_end", "outcome": "answered"},
        {"type": "user", "text": "Another question."},
    ])
    assert compaction.cut_points(body) == [0, 2, 5]
    result = entries.make(
        "tool_result", id="deferred-result", origin="tool",
        links=(entries.Link("answers", target), entries.Link(replay.RECONCILES, body[1].entry.id)),
    )
    body[1] = timeline.LogRecord(seq=body[1].seq, entry=result)
    assert compaction.cut_points(body) == [0, 2, 5]


def test_a_deleted_sessions_results_go_to_the_trash_with_its_log(
    make_runtime, paths,
):
    runtime = make_runtime({"q": ScriptedModel([{"content": "one"}])})
    sid = send(runtime, "q")["session"]
    run_until_idle(runtime)
    results = paths.sessions / "results" / sid
    results.mkdir(parents=True)
    (results / "bash-c1.txt").write_text("the whole output")
    runtime.delete(sid)
    assert not results.exists()
    [kept] = paths.trash.rglob("bash-c1.txt")
    assert kept.read_text() == "the whole output"


# --------------------------------------------------------------- meter


def session_record(**settings):
    return {"seq": 1, "type": "session",
            "settings": {"context_limit": 1_000_000, **settings}}


def test_the_meter_is_the_last_call_and_its_cache_share_under_the_line():
    records = [
        session_record(),
        {"type": "user", "text": "q"},
        {"type": "assistant", "prompt_tokens": 40_000, "cached_tokens": 38_400,
         "completion_tokens": 2_000},
    ]
    assert timeline.context_meter(entry_records(records)) == {
        "tokens": 42_000, "line": 1_000_000, "cached_share": 0.96,
    }
    records.append({"type": "compaction", "tokens_after": 9_000})
    assert timeline.context_meter(entry_records(records)) == {
        "tokens": 9_000, "line": 1_000_000, "cached_share": None,
    }


def test_the_meters_line_is_the_setting_never_past_the_window():
    records = entry_records([
        session_record(), {"type": "assistant", "prompt_tokens": 10},
    ])
    assert timeline.context_meter(records, 200_000)["line"] == 200_000
    assert timeline.context_meter(records, 2_000_000)["line"] == 1_000_000
    # An older log's own copy of the setting is left unread
    old = entry_records([session_record(compact_at_tokens=200_000), records[1]])
    assert timeline.context_meter(old)["line"] == 1_000_000


def test_a_switch_moves_the_meters_line_and_no_call_means_no_meter():
    switch = {"type": "note", "kind": "switch",
              "settings": {"context_limit": 131_072}}
    assert timeline.context_meter(entry_records([session_record(), switch])) is None
    meter = timeline.context_meter(entry_records([
        session_record(), switch, {"type": "assistant", "prompt_tokens": 10},
    ]))
    assert meter["line"] == 131_072
    # A server that doesn't report cached tokens shows no share
    assert meter["cached_share"] is None


def test_the_meter_reads_in_a_few_words():
    meter = {"tokens": 42_300, "line": 1_000_000, "cached_share": 0.957}
    assert render.meter_text(meter) == "context 42k/1M · cache 96%"
    assert render.meter_text({**meter, "cached_share": None}) == "context 42k/1M"
    assert render.meter_text({"tokens": 950, "line": 131_072,
                              "cached_share": None}) == "context 950/131k"
    assert render.short_tokens(1_500_000) == "1.5M"
    assert render.meter_text(None) == ""


def test_the_status_line_carries_the_meter():
    client = type("Client", (), {
        "session": "s1", "ask": None, "running": False, "mode": "readOnly",
        "network": "on", "model": "deepseek/swift", "workspace": "/tmp",
        "context": {"tokens": 42_000, "line": 1_000_000, "cached_share": 0.96},
    })()
    pieces = controller.status_pieces(client, {"state": "idle"}, {})
    assert pieces[-1] == "context 42k/1M · cache 96%"


def test_a_compaction_reads_as_a_line_in_the_transcripts():
    record = {"entry": {
        "type": "context/compaction_handoff",
        "fields": {
            "reason": "line", "summary": "…",
            "tokens_before": 812_000, "tokens_after": 96_000,
        },
    }}
    assert render.compaction_text(record) == (
        "context compacted at its line, handed off: 812k → 96k tokens"
    )
    told = {"entry": {
        "type": "context/compaction_handoff",
        "fields": {
            **record["entry"]["fields"], "reason": "zero",
            "instructions": {"zero": "the ports\nand the paths"},
        },
    }}
    assert render.compaction_text(told) == (
        'context compacted asked by ZERO, handed off: 812k → 96k tokens, '
        'keeping "the ports and the paths"'
    )
    failed = {"entry": {
        "type": "context/compaction_failed",
        "fields": {
            "reason": "user",
            "error": "CompactionFailed: the handoff call came back empty",
        },
    }}
    assert render.compaction_text(failed) == (
        "compaction asked by you failed: CompactionFailed: the handoff call "
        "came back empty"
    )
    nothing = {"entry": {
        "type": "context/nothing_to_compact",
        "fields": {"reason": "user"},
    }}
    assert render.compaction_text(nothing) == (
        "compaction asked by you: nothing to hand off, as the context holds "
        "only its newest step"
    )
    assert "context/nothing_to_compact" in render.COMPACTION_RECORDS
