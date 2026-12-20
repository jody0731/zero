"""Durable event waits across deadlines, stops, restart and commit races."""

import json
import re
import threading
import time

import pytest

from core import entries, tools
from dev.evalkit.scripted import ScriptedModel
from test_runtime import log_of, send
from components.wait.tool import NOT_HERE, came_text, held_text, wait


NOTICE = {"text": "Background job job-1 ended", "source": "job", "inbox": "n1"}
MESSAGE = {"text": "and the docs too", "source": "cli", "inbox": "m1"}


def test_what_came_is_said_by_kind():
    assert came_text([NOTICE]) == "1 notice"
    assert came_text([NOTICE, {**NOTICE, "source": "subagent"}]) == "2 notices"
    assert came_text([MESSAGE]) == "1 message"
    assert came_text([NOTICE, MESSAGE, MESSAGE]) == "1 notice and 2 messages"


def test_how_long_it_held_reads_in_seconds_then_minutes():
    assert held_text(41.6) == "42 s"
    assert held_text(150) == "2.5 min"
    assert held_text(75 * 60) == "75 min"


def test_wait_accepts_real_deadlines_and_refuses_invalid_predicates():
    for bad in (
        {"wait_seconds": -1}, {"wait_seconds": 3601}, {"wait_seconds": "5"},
        {"agent_ids": ["a", "b"], "until": "any_event", "since_seq": 3},
        {"agent_ids": ["a"], "until": "any_event", "mentions": ["x"]},
        {"wait_seconds": True}, {"until": "never"}, {"until": "quiet"},
        {"until": "any_settled"}, {"since_seq": 1}, {"agent_ids": [1]}, {"minutes": 1},
    ):
        args, error = tools.check("wait", json.dumps(bad))
        assert args is None and "bad call to wait" in error, bad
    for good in ({}, {"wait_seconds": 0.5}, {"wait_seconds": 0}, {"wait_seconds": 3600}):
        assert tools.check("wait", json.dumps(good)) == (good, None)


def test_it_is_offered_where_a_server_carries_the_session():
    def offered(context):
        return "wait" in {s["function"]["name"] for s in tools.schemas({}, context)}

    assert offered({"on_a_server": True})
    assert not offered({})
    assert wait() == NOT_HERE


def test_it_asks_nobody_and_the_same_call_waits_again():
    from components.permissions import approval

    assert approval.crossing_of("wait", {"wait_seconds": 300}) is None
    assert tools.has_trait("wait", "changing")
    assert tools.summary("wait", {"wait_seconds": 300}, "") == "wait: up to 5.0 min"
    assert tools.summary("wait", {}, "") == "wait: up to 50 s"


def test_it_says_what_it_costs_and_gives_no_rule():
    text = tools.TOOLS["wait"]["schema"]["function"]["description"].lower()
    assert "no model calls while the turn is held" in text
    assert "an arriving message is read at the next step" in text
    for word in ("should", "must", "never", "always", "sparingly", "prefer"):
        assert word not in text, word


def parked(runtime, *targets):
    with runtime.activity:
        assert runtime.activity.wait_for(
            lambda: runtime.services["wait"].has_held_turns() and not runtime.runner_count
            and not runtime.leaving_count, timeout=5,
        )
    for sid in targets:
        assert runtime.store.open_ask(sid)["kind"] == "observation"
        assert runtime.session_snapshot(sid)[0]["status"] == "running"
        assert runtime.session_snapshot(sid)[0]["pending_ask"] is None
        assert not runtime.settled(sid)
    assert runtime.busy_with()["observing"] == sorted(targets)
    waits = runtime.services["wait"]
    with waits.condition:
        assert waits.condition.wait_for(lambda: waits.worker is None, timeout=1)
    assert not any(t.name == "event-waits" for t in threading.enumerate())
    assert not any(t.name in {f"session-{sid}" for sid in targets} for t in threading.enumerate())


def waiting(**options):
    return {"tools": [("wait", {"wait_seconds": 60, **options})]}


@pytest.mark.parametrize("restart", [False, True])
def test_a_held_turn_goes_on_when_a_message_comes(make_runtime, paths, restart):
    model = ScriptedModel([waiting(), {"content": "done"}])
    runtime = make_runtime({"q": model})
    try:
        sid = send(runtime, "q")["session"]
        runtime.start()
        parked(runtime, sid)
        if restart:
            runtime.stop()
            runtime.store.close()
            runtime = make_runtime({"q": model})
            runtime.start()
            parked(runtime, sid)
        started = time.monotonic()
        response = send(runtime, "more", session=sid)
        assert response["handled_as"] == "steered"
        assert runtime.wait(timeout=4)
        assert time.monotonic() - started < 4
        records = log_of(paths, sid)
        result, = [r for r in records if entries.has(r.entry, "tool_result")]
        assert re.fullmatch(r"Held \d+ s: 1 message came, read at the next step\.", result.entry.get("result"))
        steer, = [r for r in records if r.entry.get("steer")]
        assert steer.entry.get("text") == "more" and steer.seq > result.seq
        assert records[-1].entry.get("answer") == "done"
        assert "more" in model.calls[1][-1]["content"]
        assert len(model.calls) == 2
        assert all("observ" not in item["entry"]["type"]
                   for item in runtime.read_session_snapshot(sid)["records"])
    finally:
        runtime.stop()


def test_deadline_without_polling_and_multiple_calls_resume_in_order(make_runtime):
    model = ScriptedModel([{"tools": [("wait", {"wait_seconds": 0.12}), ("wait", {"wait_seconds": 0})]},
                           {"content": "done"}])
    runtime = make_runtime({"q": model})
    try:
        sid = send(runtime, "q")["session"]
        started = time.monotonic()
        runtime.start()
        assert runtime.wait(timeout=4)
        assert 0.1 < time.monotonic() - started < 4
        records = runtime.read_branch(sid)
        results = [r.entry for r in records if entries.has(r.entry, "tool_result")]
        assert len(results) == 2 and all("nothing came" in r.get("result") for r in results)
        assert records[-1].entry.get("answer") == "done"
        assert records[-1].entry.get("wait_seconds") == 0
    finally:
        runtime.stop()


def test_board_peer_can_message_and_wait_for_posts_without_private_progress(make_runtime, tmp_path):
    reader = ScriptedModel([])
    writer = ScriptedModel([{"content": "Private work."}])
    runtime = make_runtime({"reader": reader, "writer": writer})
    try:
        sid, peer = [
            runtime.start_session({"title": name, "workspace": str(tmp_path), "source": "cli"})
            for name in ("reader", "writer")
        ]
        boards = runtime.services["boards"]
        board = boards.command("", "open", members=[sid, peer])["board_id"]
        boards.command("", "post", board_id=board, message="Already read")
        reader.script.extend([
            {"tools": [("message", {"to": peer, "message": "Please post your findings."})]},
            waiting(board_id=board, since_seq=1, agent_ids=[peer], until="any_event"),
            waiting(board_id=board, since_seq=1),
            {"content": "Read the update."},
        ])
        send(runtime, "reader", session=sid)
        runtime.start()
        parked(runtime, sid)
        assert "Please post your findings." in str(writer.calls)
        refusal = str(reader.calls[2])
        assert "outside the available contacts" in refusal and "without agent_ids" in refusal
        assert "wait(board_id=..., since_seq=...)" in refusal
        assert "Private work." not in refusal
        boards.command("", "post", board_id=board, message="Shared result")
        assert runtime.wait(timeout=4)
        assert "Shared result" in str(reader.calls[-1])
        assert "Already read" not in str(reader.calls[-1])
        assert "Private work." not in str(reader.calls[-1])
    finally:
        runtime.stop()


def test_wait_for_mentions_and_stop_have_no_parked_runner(make_runtime, tmp_path):
    models = {str(i): ScriptedModel([]) for i in range(12)}
    runtime = make_runtime(models)
    try:
        ids = [runtime.start_session({"title": title, "workspace": str(tmp_path), "source": "cli"})
               for title in models]
        boards = runtime.services["boards"]
        board = boards.command("", "open", members=ids)["board_id"]
        for sid, (name, model) in zip(ids, models.items(), strict=True):
            model.script.extend([waiting(board_id=board, mentions=["@test"]), {"content": "done"}])
            send(runtime, name, session=sid)
        runtime.start()
        parked(runtime, *ids)
        boards.command("", "post", board_id=board, message="For @others")
        assert not runtime.wait(timeout=0.1)
        assert all(len(m.calls) == 1 for m in models.values())
        started = time.monotonic()
        runtime.stop_turn(ids[0], "enough", "cli")
        assert time.monotonic() - started < 2
        boards.command("", "post", board_id=board, message="For @test")
        assert runtime.wait(timeout=6)
        assert len(models["0"].calls) == 1
        assert runtime.read_branch(ids[0])[-1].entry.get("outcome") in ("stopped", "interrupted")
        for model in list(models.values())[1:]:
            assert len(model.calls) == 2
            assert "For @test" in str(model.calls[-1])
            assert "For @others" not in str(model.calls[-1])
    finally:
        runtime.stop()


def test_the_turn_deadline_counts_tool_waits(make_runtime):
    runtime = make_runtime({"q": ScriptedModel([waiting()])})
    try:
        sid = runtime.start_session({"source": "cli", "title": "q", "timeout_seconds": 0.5})
        send(runtime, "q", session=sid)
        runtime.start()
        parked(runtime, sid)
        assert runtime.wait(timeout=3)
        assert runtime.read_branch(sid)[-1].entry.get("outcome") == "timed_out"
    finally:
        runtime.stop()


def test_quiet_observes_every_peer_and_inbox_in_a_single_commit(make_runtime):
    from server import observations

    runtime = make_runtime({})
    try:
        ids = [runtime.start_session({"source": "cli", "title": name}) for name in ("A", "B")]
        a, b = ids
        runtime.store.update_session(a, state="running")
        observer = runtime.services["agents"].wait_for("", ids, 10, "quiet")
        assert observer[0] == "park"
        def handoff(db):
            runtime.store.queue_notice(db, "handoff", b, "subagent", {"text": "ready"})
            db.execute("UPDATE sessions SET state='idle' WHERE id=?", (a,))
        runtime.store.write(handoff)
        current = observations.snapshot(runtime, ids)
        assert current[a].quiet and not current[b].quiet
        assert observations.ready(current, "any_settled", {})
        assert not observations.ready(current, "all_settled", {})
        assert observer[3]() == (None, None)
        runtime.store.mark_steer_done("handoff", session=b)
        assert not observer[3]()[0]["timed_out"]
    finally:
        runtime.stop()


@pytest.mark.parametrize("wake", ["board", "deadline", "stop"])
def test_lost_isolation_ends_an_observing_child_and_preserves_its_receipt(
    make_runtime, monkeypatch, wake,
):
    from dataclasses import replace
    import operating_system

    parent = ScriptedModel([{"content": "Ready."}, {"content": "Received."}])
    child = ScriptedModel([])
    models = {"Parent": parent, "Reader": child}
    runtime = make_runtime(models)
    try:
        sid = send(runtime, "Parent", mode="readOnly", network="on")["session"]
        runtime.start()
        assert runtime.wait(timeout=5)
        agents = runtime.services["subagents"]
        board = runtime.services["boards"].command("", "open", members=[sid])["board_id"]
        child.script.append(waiting(board_id=board, wait_seconds=0.8 if wake == "deadline" else 20))
        reader, error = agents.start(
            sid, runtime.harness(sid), "Review", "fresh", "Reader", 1,
            network="off", boards=[board],
        )
        assert reader, error
        parked(runtime, reader)
        profile = operating_system.probe()
        unavailable = replace(profile, sandbox=replace(
            profile.sandbox, blocks_network=False, network_problem="Offline isolation unavailable.",
        ))
        monkeypatch.setattr(operating_system, "probe", lambda **kw: unavailable)
        if wake == "stop":
            assert agents.stop(sid, reader).startswith("Stopped ")
        elif wake == "board":
            runtime.services["boards"].command("", "post", board_id=board, message="Go")
        assert runtime.wait(timeout=5)
        assert reader not in runtime.blocked
        assert runtime.store.open_ask(reader) is None
        assert runtime.services["wait"].busy_with()["observing"] == []
        end = runtime.read_branch(reader)[-1].entry
        assert end.get("outcome") == ("stopped" if wake == "stop" else "failed")
        assert len(child.calls) == 1
        if wake != "stop":
            assert "Offline isolation unavailable" in end.get("detail")
            assert "Offline isolation unavailable" in str(parent.calls[-1])
        runtime.stop()
        runtime.store.close()
        runtime = make_runtime(models)
        runtime.start()
        assert runtime.wait(timeout=5)
        assert runtime.store.open_ask(reader) is None
        assert runtime.read_branch(reader)[-1].entry.id == end.id
        assert len(child.calls) == 1
    finally:
        runtime.stop()


def test_transient_wake_failure_keeps_the_turn_stoppable(make_runtime, monkeypatch):
    model = ScriptedModel([waiting(wait_seconds=0.2)])
    runtime = make_runtime({"Reader": model})
    try:
        sid = send(runtime, "Reader")["session"]
        attempted = threading.Event()
        original = runtime.admit

        def unavailable(message, *args, **kwargs):
            if message.reply_to:
                attempted.set()
                raise OSError("Temporary write failure")
            return original(message, *args, **kwargs)

        monkeypatch.setattr(runtime, "admit", unavailable)
        runtime.start()
        assert attempted.wait(5)
        assert runtime.stop_turn(sid, "stop", "cli")["stopped"]
        assert runtime.wait(timeout=3)
        assert sid not in runtime.blocked
        assert runtime.store.open_ask(sid) is None
        assert runtime.read_branch(sid)[-1].entry.get("outcome") == "stopped"
        assert len(model.calls) == 1
    finally:
        runtime.stop()


@pytest.mark.parametrize("until", ["quiet", "all_settled"])
def test_batch_keeps_completed_child_reports_but_yields_to_asks_and_steers(make_runtime, until):
    runtime = make_runtime({})
    try:
        sid, a, b = [runtime.start_session({"source": "cli", "title": name}) for name in ("Lead", "A", "B")]
        runtime.store.update_session(b, state="running")
        service = runtime.services["wait"]
        watch = dict(started_at=time.time(), deadline=time.time()+30, targets=[a, b], until=until,
                     board_id=None, cursors={})
        def notify(key, source, **fields):
            runtime.store.write(lambda db: runtime.store.queue_notice(
                db, key, sid, source, {"text": "ready", **fields},
            ))
        notify("done", "subagent", sender_session=a, completed_session=a)
        assert service.result(sid, watch) is None
        for key, sender in (("ask", "subagent"), ("user", "cli"), ("caller", "mcp")):
            notify(key, sender, sender_session=b)
            assert "came" in service.result(sid, watch)
            runtime.store.mark_steer_done(key, session=sid)
            assert service.result(sid, watch) is None
        runtime.store.update_session(b, state="idle")
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(runtime.services["agents"], "snapshot", lambda owner, sid: {"agent_id": sid})
            assert list(json.loads(service.result(sid, watch))["agents"]) == [a, b]
        assert [s["inbox"] for s in runtime.store.steers(sid, 0)] == ["done"]
    finally:
        runtime.stop()
