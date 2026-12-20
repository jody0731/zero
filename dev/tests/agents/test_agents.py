"""Agent observations across real admission, durable inboxes, forks and restarts."""

from concurrent.futures import ThreadPoolExecutor
import threading
import time

import pytest

from core.attribution import Actor
from dev.evalkit.scripted import ScriptedModel
from server import agent_scope, observations
from server.services import Principal, Refused
from test_runtime import run_until_idle, send


STARTER = Principal(actor=Actor("caller", "one", "One"))
OTHER = Principal(actor=Actor("caller", "other", "Other"))
REQUIRED = {"agent_id", "state", "reply", "ask", "from_user", "workspace", "worktree",
            "settings", "seq", "usage"}


def call(runtime, operation, *, principal=STARTER, key=None, **fields):
    name = "agent/" + operation
    req = {"message": name, "id": key or str(time.monotonic_ns()), "source": "mcp", **fields}
    response = runtime.messages[name](req, principal)
    assert response["ok"], response
    if "receipt" in response:
        assert REQUIRED <= response["receipt"].keys()
        return response["receipt"]
    return response


def test_background_admission_is_atomic_idempotent_and_unbound_is_private(make_runtime, paths):
    model = ScriptedModel([{"content": "bad answer"}, {"content": '{"ok":true}'}])
    runtime = make_runtime({"Inspect": model})
    try:
        launch = dict(text="Inspect", frame="Evidence only.", tools=[], subagents=False,
                      reply_schema={"type": "object", "required": ["ok"]}, wait_seconds=0)
        board = runtime.services["boards"].command("caller:one", "open", name="mesh")
        launch["boards"] = [board["board_id"]]
        for fields in (
            {"boards": ["unknown"]}, {"contacts": ["unknown"]}, {"place": "/"},
            {"model": "unknown/no-such"}, {"tools": ["made_up_tool"]},
            {"reply_schema": {"type": "bad"}}, {"turn_timeout_seconds": -1},
            {"wait_seconds": 3601}, {"wait_seconds": True}, {"wait_seconds": float("nan")},
        ):
            with pytest.raises(Refused):
                call(runtime, "start", **{**launch, **fields})
            assert runtime.store.sessions() == []
        with ThreadPoolExecutor(max_workers=10) as pool:
            copies = list(pool.map(lambda _: call(runtime, "start", key="one", **launch), range(20)))
        sid, = runtime.store.session_ids()
        assert all(r["agent_id"] == sid and r["state"] == "running" for r in copies)
        assert copies[0]["workspace"] == str(paths.home / "workspaces" / sid)
        assert len(list((paths.home / "workspaces").iterdir())) == 1
        checkout = runtime.services["worktrees"].checkout(sid)
        assert checkout.root == paths.home / "workspaces" / sid
        assert len(runtime.store.rows(sid)) == 1
        with pytest.raises(Refused, match="different"):
            call(runtime, "start", key="one", **{**launch, "text": "altered"})
        assert not call(runtime, "list", principal=OTHER)["agents"]
        for op, fields in (
            ("read", {"agent_id": sid}), ("send", {"agent_id": sid, "text": "cheat"}),
            ("stop", {"agent_id": sid}), ("wait", {"agent_ids": [sid]}),
            ("start", {"text": "copy", "fork_from": sid}),
        ):
            with pytest.raises(Refused, match="outside"):
                call(runtime, op, principal=OTHER, **fields)
        run_until_idle(runtime)
        assert not runtime.harness(sid).tool_schemas()
        assert "Evidence only." in model.calls[0][0]["content"]
        assert runtime.sessions()[0]["frame"] == launch["frame"]
        assert len(model.calls) == 2
        result, = call(runtime, "wait", agent_ids=[sid])["receipts"]
        assert result["state"] == "idle"
        assert result["reply"] == {"answer": '{"ok":true}', "data": {"ok": True}}
        assert "events" not in result and not result["from_user"]
        assert result["settings"]["subagents"] is False
        assert len(call(runtime, "list", state="idle")["agents"]) == 1
        assert runtime.services["boards"].command(agent_scope.agent(sid), "read")["boards"]
    finally:
        runtime.stop()


def test_parked_answer_and_human_receipt_are_scoped_and_survive_restart(make_runtime, tmp_path):
    model = ScriptedModel([
        {"tools": [("ask", {"question": "Which city?"})]},
        {"content": "Toronto."}, {"content": "Follow-up."},
    ])
    runtime = make_runtime({"Probe": model})
    try:
        runtime.start()
        result = call(runtime, "start", text="Probe", workspace=str(tmp_path))
        sid = result["agent_id"]
        assert result["state"] == "waiting_for_answer" and result["ask"]["id"]
        assert not call(runtime, "wait", agent_ids=[sid], until="all_settled")["timed_out"]
        assert call(runtime, "wait", agent_ids=[sid], until="quiet", wait_seconds=0)["timed_out"]
        first = call(runtime, "send", agent_id=sid, ask_id=result["ask"]["id"], text="Toronto")
        assert first["state"] == "idle" and first["reply"]["answer"] == "Toronto."
        assert first["ask"] is None
        with pytest.raises(Refused, match="Current seq"):
            call(runtime, "send", agent_id=sid, expected_seq=result["seq"], text="stale")
        send(runtime, "from cockpit", session=sid)
        run_until_idle(runtime)

        def read(_):
            return call(runtime, "read", agent_id=sid, limit=2)
        with ThreadPoolExecutor(max_workers=10) as pool:
            responses = list(pool.map(read, range(15)))
        delivered = [r for response in responses for r in response["from_user"]]
        assert [item["message"] for item in delivered] == ["from cockpit"]
        assert all(r["has_more"] and len(r["events"]) == 2 for r in responses)
        page = responses[0]
        events = [*page["events"]]
        while page["has_more"]:
            page = call(runtime, "read", agent_id=sid, limit=2, since_seq=events[-1]["seq"])
            events.extend(page["events"])
        assert events == call(runtime, "read", agent_id=sid)["events"]
        assert page["reply"]["answer"] == "Follow-up."
        with pytest.raises(Refused):
            call(runtime, "read", agent_id=sid, limit=501)
    finally:
        runtime.stop()
        runtime.store.close()
    restored = make_runtime({})
    try:
        restored.start()
        assert not call(restored, "read", agent_id=sid)["from_user"]
    finally:
        restored.stop()


def test_quiet_is_one_snapshot_and_message_wakes_at_queue_commit(make_runtime, monkeypatch):
    model = ScriptedModel([{"content": "Ready."}, {"content": "Again."}])
    runtime = make_runtime({"Mind": model})
    try:
        runtime.start()
        result = call(runtime, "start", text="Mind")
        sid = result["agent_id"]
        run_until_idle(runtime)
        assert not call(runtime, "wait", agent_ids=[sid], until="quiet")["timed_out"]
        service = runtime.services["agents"]
        waiting = [service.wait_for("caller:one", [sid], 4, until)
                   for until in ("message", "any_event")]
        assert all(operation[0] == "park" for operation in waiting)
        original = runtime.dispatch
        with monkeypatch.context() as context:
            context.setattr(runtime, "dispatch", lambda *_: None)
            woke = threading.Event()
            token = runtime.watcher_hub.add_wait_listener(lambda sids: woke.set() if sid in sids else None)
            try:
                send(runtime, "queued", session=sid)
                assert woke.wait(1)
            finally:
                runtime.watcher_hub.remove_wait_listener(token)
            for operation in waiting:
                result = service.resolve(operation)
                assert not result["timed_out"]
                assert result["receipts"][0]["state"] == "running"
            assert runtime.store.session(sid)["state"] == "idle"
            assert not observations.snapshot(runtime, [sid])[sid].quiet
            pending = service.wait_for("caller:one", [sid], 4, "quiet")
            assert pending[0] == "park"
        original()
        result = service.resolve(pending)
        assert not result["timed_out"] and result["receipts"][0]["reply"]["answer"] == "Again."
    finally:
        runtime.stop()


def test_followup_reply_schema_is_checked_at_admission_and_repaired_at_most_once(make_runtime):
    model = ScriptedModel([{"content": "ready"}, {"content": "bad"}, {"content": "still bad"}])
    runtime = make_runtime({"Rate": model})
    try:
        runtime.start()
        sid = call(runtime, "start", text="Rate")["agent_id"]
        with pytest.raises(Refused, match="reply_schema"):
            call(runtime, "send", agent_id=sid, text="Rate", reply_schema={"type": "unknown"})
        assert len(model.calls) == 1
        result = call(runtime, "send", agent_id=sid, text="Rate", reply_schema={"type": "boolean"})
        assert result["state"] == "failed"
        assert result["error"] == "reply_invalid"
        assert len(model.calls) == 3
    finally:
        runtime.stop()


def test_an_unsuccessful_turn_explains_the_failure_in_the_compact_receipt(make_runtime):
    runtime = make_runtime({"Empty": ScriptedModel([{"content": ""}] * 3)})
    try:
        runtime.start()
        result = call(runtime, "start", text="Empty")
        assert result["state"] == "failed"
        assert result["error"] == "3 malformed or cut-off replies in a row"
        assert "events" not in result
    finally:
        runtime.stop()
