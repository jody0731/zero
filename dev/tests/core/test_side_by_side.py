"""A step's calls side by side: calls next to each other that only read run
together, answered in their order; anything that could ask runs alone, in its
place (core/loop.py's run_calls, "side_by_side" trait and veto hooks)."""

import json
import threading
import time

import pytest
from helpers import tool_results

from core.prompts import load_prompts
from core import entries, tools
from core.asking import PARK
from core.control import Control
from core.llm import QuotaExhausted
from core.records import Call, Step, Turn

NAP_SECONDS = 0.4


@pytest.fixture
def looks(monkeypatch):
    """Two test tools: `look` sleeps NAP_SECONDS and may run side by side;
    `poke` changes nothing either but says nothing of side by side. Each
    keeps (name, start, end) of its runs in the list returned."""
    runs = []

    @tools.tool(load_prompts(__file__), traits=("side_by_side",), injected=("stop",),
                metadata={"permissions": {"needs_permission": lambda args: False}})
    def look(thing: str, stop=None):
        if thing == "quota":
            raise QuotaExhausted({"observation": "Fixture quota exhausted"})
        start = time.monotonic()
        while time.monotonic() - start < NAP_SECONDS:
            if stop is not None and stop.is_set():
                from core.control import Stopped
                raise Stopped("stop")
            time.sleep(0.01)
        runs.append((thing, start, time.monotonic()))
        return f"looked at {thing}"

    @tools.tool(load_prompts(__file__),
                metadata={"permissions": {"needs_permission": lambda args: False}})
    def poke(thing: str):
        runs.append((f"poke {thing}", time.monotonic(), time.monotonic()))
        return f"poked {thing}"

    monkeypatch.setitem(tools.TOOLS, "look", look.declared)
    monkeypatch.setitem(tools.TOOLS, "poke", poke.declared)
    return runs


def overlapped(a, b):
    return a[1] < b[2] and b[1] < a[2]


def test_calls_that_only_read_run_side_by_side_and_answer_in_order(
        scripted, looks):
    session, model = scripted([
        {"tools": [("look", {"thing": "a"}), ("look", {"thing": "b"}),
                   ("look", {"thing": "c"})]},
        {"content": "Done."},
    ])
    started = time.monotonic()
    assert session.run_turn("look at three") == "answered"
    # Three naps of NAP_SECONDS in about the time of one
    assert time.monotonic() - started < NAP_SECONDS * 2
    assert overlapped(looks[0], looks[1]) and overlapped(looks[1], looks[2])
    assert tool_results(session) == ["looked at a", "looked at b", "looked at c"]
    records = [r for r in session.log.records() if entries.has(r.entry, "tool_result")]
    assert [r.entry.get("arguments") for r in records] == [
        '{"thing": "a"}', '{"thing": "b"}', '{"thing": "c"}']


def test_a_call_that_isnt_side_by_side_runs_alone_in_its_place(scripted, looks):
    session, _ = scripted([
        {"tools": [("look", {"thing": "a"}), ("look", {"thing": "b"}),
                   ("poke", {"thing": "x"}), ("look", {"thing": "c"})]},
        {"content": "Done."},
    ])
    session.run_turn("q")
    by_name = {run[0]: run for run in looks}
    assert overlapped(by_name["a"], by_name["b"])
    # The poke after both, the last look after the poke
    assert by_name["poke x"][1] >= max(by_name["a"][2], by_name["b"][2])
    assert by_name["c"][1] >= by_name["poke x"][2]
    assert tool_results(session) == [
        "looked at a", "looked at b", "poked x", "looked at c"]


def test_a_command_never_runs_beside_another_call(scripted, looks):
    # bash runs alone between the reads
    session, _ = scripted([
        {"tools": [("look", {"thing": "a"}), ("run_command", {"command": "echo hi"}),
                   ("look", {"thing": "b"})]},
        {"content": "Done."},
    ])
    session.run_turn("q")
    a, b = looks
    assert not overlapped(a, b)
    results = tool_results(session)
    assert results[0] == "looked at a" and "hi" in results[1]


def test_the_same_call_twice_waits_and_the_repeat_guard_holds_it(
        scripted, looks):
    session, _ = scripted([
        {"tools": [("look", {"thing": "a"}), ("look", {"thing": "a"})]},
        {"content": "Done."},
    ])
    session.run_turn("q")
    assert len(looks) == 1
    results = tool_results(session)
    assert results[0] == "looked at a"
    assert results[1].startswith("Not run: the same call ran at step 1")


def test_a_stop_reaches_every_call_in_flight(scripted, looks):
    session, _ = scripted([
        {"tools": [("look", {"thing": "a"}), ("look", {"thing": "b"}),
                   ("run_command", {"command": "echo never"})]},
        {"content": "never read"},
    ])
    control = Control()
    threading.Timer(NAP_SECONDS / 4, control.stop.set).start()
    turn = session.open_turn("q", control=control)
    assert session.run(turn) == "interrupted"
    results = [
        r.entry.get("result")
        for r in session.log.records()
        if entries.has(r.entry, "tool_result")
    ]
    # Both looks cut off while they ran, the command never started
    assert results[0].startswith("Interrupted by the user while running")
    assert results[1].startswith("Interrupted by the user while running")
    assert results[2].startswith("Not run: the user interrupted the turn")
    assert looks == []


def test_model_quota_preserves_completed_siblings_and_stops_the_rest(scripted, looks):
    session, _ = scripted([{"tools": [
        ("look", {"thing": "a"}), ("look", {"thing": "quota"}),
        ("look", {"thing": "b"}), ("poke", {"thing": "later"}),
    ]}])
    assert session.run_turn("q") == "quota_exhausted"
    assert sorted(run[0] for run in looks) == ["a", "b"]
    first, quota, last, later = [
        record.entry for record in session.log.records()
        if entries.has(record.entry, "tool_result")
    ]
    assert first.get("result") == "looked at a"
    assert quota.get("failed") and "Fixture quota exhausted" in quota.get("result")
    assert last.get("result") == "looked at b"
    assert later.get("closed") == "not_started"
    assert len(session.log.unfinished_turn()) == 0


def test_one_that_asks_after_all_parks_after_those_before_it_answered(
        scripted, looks):
    # A test's rule makes the second look ask: the first is answered first,
    # so the parked step's later calls are only those after it
    session, _ = scripted(
        [{"tools": [("look", {"thing": "a"}), ("look", {"thing": "b"}),
                    ("look", {"thing": "c"})]}],
        ask=PARK, ask_when=lambda call: call.args.get("thing") == "b",
    )
    assert session.run_turn("q") == "waiting"
    assert tool_results(session) == ["looked at a"]
    ask = [r for r in session.log.records() if entries.has(r.entry, "ask")][0]
    assert ask.entry.get("tool") == "look"
    assert [run[0] for run in looks] == ["a"]


def test_which_calls_may_run_side_by_side(scripted):
    session, _ = scripted([], network="on")
    step = Step(Turn(session, "Check tool scheduling"), 1)

    def may_run_together(name, args):
        raw = entries.make("tool_call", id="call", origin="model", fields={
            "call_id": "call", "name": name, "arguments": json.dumps(args),
        })
        call = Call(step, raw)
        assert call.error is None
        return session.goes_side_by_side(call, ())

    assert may_run_together("read_file", {"path": "x"})
    assert may_run_together("search_web", {"query": "x"})
    assert may_run_together("fetch_url", {"url": "https://example.org"})
    assert may_run_together(
        "fetch_url", {"url": "http://localhost"}
    )
    for name, args in (("run_command", {"command": "ls"}),
                       ("write_file", {"path": "x", "content": "text"}),
                       ("compact", {}), ("wait", {"wait_seconds": 60})):
        assert not may_run_together(name, args)


def test_a_crashing_side_by_side_veto_hook_fails_closed_to_serial(scripted, looks):
    from core.hooks import Hook

    class BrokenVeto(Hook):
        def allows_side_by_side(self, call):
            raise RuntimeError("veto boom")

    session, _ = scripted([
        {"tools": [("look", {"thing": "a"}), ("look", {"thing": "b"})]},
        {"content": "Done."},
    ], hooks=[BrokenVeto()])
    assert session.run_turn("look serially") == "answered"
    a, b = looks
    assert not overlapped(a, b)
    errors = [
        err for r in session.log.records()
        for err in (r.entry.get("hook_errors") or ())
    ]
    assert any("veto boom" in err["error"] for err in errors)


@pytest.mark.parametrize("tool, reads, changes", [
    ("skills", ("list", "search", "read"), ("write",)),
    ("board", ("read",), ("open", "post")),
    ("mcp_servers", ("list",), ("add", "remove")),
    ("subagents", ("list", "read"), ("stop", "archive")),
])
def test_action_traits_and_repeat_invalidation(tool, reads, changes):
    from types import SimpleNamespace
    from components.limits.repeats import RepeatGuard

    guard = RepeatGuard({"repeat_after_seconds": 30})

    def make(action, name=tool):
        args = {"action": action}
        return SimpleNamespace(tool_entry=tools.entry_of(name), args=args, notes={}, key=(name, action),
                               ran=True, error=None, step=SimpleNamespace(number=1))

    live = tool in {"board", "subagents", "mcp_servers"}
    for mutation in changes:
        other = make("read", "skills")
        other.key = ("skills", "read", "other")
        guard.after_tool(other)
        for observation in reads:
            call = make(observation)
            assert tools.has_trait(tool, "side_by_side", call.args)
            assert tools.has_trait(tool, "changing", call.args) is live
            assert not guard.before_tool(call)
            guard.after_tool(call)
            assert (guard.before_tool(make(observation)) is None) is live
            assert guard.before_tool(other)
        changed = make(mutation)
        assert not tools.has_trait(tool, "side_by_side", changed.args)
        assert tools.has_trait(tool, "changing", changed.args)
        assert all((guard.before_tool(make(action)) is None) is live for action in reads)
        guard.after_tool(changed)
        assert not guard.before_tool(other)
        assert all(not guard.before_tool(make(action)) for action in reads)
