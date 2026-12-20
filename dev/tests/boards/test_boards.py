"""Scoped board events commit without paying for an idle reader's next turn."""

import json
from concurrent.futures import ThreadPoolExecutor

import pytest

from core import attribution, tools
from dev.evalkit.scripted import ScriptedModel
from server import agent_scope
from server.services import Principal, Refused
from test_runtime import run_until_idle, send


def offered(session):
    return {item["function"]["name"] for item in session.tool_schemas()}


def test_posts_are_sequenced_scoped_and_survive_restart_without_inbox_work(make_runtime):
    models = {name: ScriptedModel([{"content": "Ready."}]) for name in ("A", "B", "C")}
    runtime = make_runtime(models)
    try:
        a, b, c = [send(runtime, name)["session"] for name in models]
        run_until_idle(runtime)
        left, right, outside = map(agent_scope.agent, (a, b, c))
        initial = runtime.harness(a).tool_schemas()
        assert "board" in offered(runtime.harness(a))
        service = runtime.services["boards"]
        with pytest.raises(Refused, match="contacts"):
            service.command(left, "open", name="mesh", members=[b])
        creation = dict(action="open", name="mesh", members=[a, b], key="one")
        board = service.command("", **creation)
        board_id = board["board_id"]
        assert len(board["members"]) == 3 and board["seq"] == 0
        assert service.command("", **creation) == board
        with pytest.raises(Refused, match="different"):
            service.command("", **{**creation, "name": "changed"})
        assert runtime.harness(a).tool_schemas() == initial
        assert "board" in offered(runtime.harness(b))
        assert "board" in offered(runtime.harness(c))
        assert service.command(outside, "read")["boards"] == []
        with pytest.raises(Refused, match="memberships"):
            service.command(outside, "read", board_id=board_id)
        with pytest.raises(Refused, match="memberships"):
            service.command(outside, "post", board_id=board_id, message="hidden")
        with pytest.raises(Refused, match="contacts"):
            agent_scope.require(runtime.store, left, [b])
        before = {sid: runtime.store.rows(sid) for sid in (a, b, c)}

        def post(i):
            return service.command(
                left if i % 2 else right, "post", board_id=board_id,
                message=f"Item {i} @a @a x@y", key=str(i),
            )

        with ThreadPoolExecutor(max_workers=16) as workers:
            posted = list(workers.map(post, [*range(60), *range(60)]))
        assert posted[:60] == posted[60:]
        assert {p["seq"] for p in posted} == set(range(1, 61))
        assert all(p["mentions"] == ["a"] for p in posted)
        with pytest.raises(Refused, match="different"):
            service.command(left, "post", board_id=board_id, message="changed", key="1")
        event = service.command(right, "post", board_id=board_id, message="Last @all @b-2")
        assert event["author"] == b and event["mentions"] == ["all", "b-2"]
        assert event["seq"] == 61
        roster = [{"id": sid} for sid in (a, b, c)]
        service.annotate(roster)
        assert [row.get("board_revision") for row in roster] == [62, 62, None]
        page = service.command(right, "read", board_id=board_id, since_seq=56, limit=4)
        assert [p["seq"] for p in page["posts"]] == [57, 58, 59, 60]
        assert page["has_more"] and page["seq"] == 61
        filtered = runtime.store.read(lambda db: service.read(db, left, board_id, mentions="nobody"))
        assert filtered["posts"] == [event]
        assert before == {sid: runtime.store.rows(sid) for sid in (a, b, c)}
        assert all(len(m.calls) == 1 for m in models.values())
    finally:
        runtime.stop()
        runtime.store.close()

    restored = make_runtime({})
    try:
        service = restored.services["boards"]
        page = service.command(right, "read", board_id=board_id, since_seq=60)
        assert page["posts"] == [event] and not page["has_more"]
        assert service.command("", **creation)["board_id"] == board_id
    finally:
        restored.stop()


def test_tools_are_attached_at_creation_and_join_rolls_back_with_agent(make_runtime):
    parent = ScriptedModel([{"content": "Ready."}, {"content": "Received."}])
    child = ScriptedModel([{"content": "Observed."}])
    runtime = make_runtime({"Parent": parent, "Reader": child})
    try:
        sid = send(runtime, "Parent")["session"]
        run_until_idle(runtime)
        session = runtime.harness(sid)
        created = tools.run_checked("board", {"action": "open", "name": "review"}, session.tool_context)
        assert not created.failed
        board = json.loads(created.output)["board_id"]
        agent = runtime.services["subagents"]
        args = (sid, session, "Observe", "fresh", "Reader", 1)
        worker, why = agent.start(*args, boards=[board, "unknown"])
        assert not worker and "membership" in why
        assert runtime.store.session_ids() == {sid}
        assert len(runtime.store.query("SELECT * FROM board_members")) == 1
        worker, why = agent.start(*args, boards=[board])
        assert worker and not why
        run_until_idle(runtime)
        context = runtime.harness(worker).tool_context
        attached = json.loads(tools.run_checked("board", {"action": "read"}, context).output)
        assert attached["board_id"] == board and attached["posts"] == []
        post = tools.run_checked("board", {"action": "post", "board_id": board, "message": "Done"}, context)
        assert json.loads(post.output)["author"] == worker
        feed = runtime.messages["board/feed"]
        human = Principal(actor=attribution.DEFAULT_USER_ACTOR)
        caller = Principal(actor=attribution.Actor("caller", "test", "Test"))
        with pytest.raises(Refused, match="human"):
            feed({"session": sid}, caller)
        service = runtime.services["boards"]
        private = service.command(agent_scope.agent(worker), "open", name="Child notes")
        listing = tools.run_checked("board", {"action": "read"}, context)
        assert {row["board_id"] for row in json.loads(listing.output)["boards"]} == {board, private["board_id"]}
        ambiguous = tools.run_checked("board", {"action": "post", "message": "Choose"}, context)
        assert ambiguous.failed and "board_id" in ambiguous.output
        for text in ("Plan", "In progress", "Shipped @all"):
            service.command(agent_scope.agent(worker), "post", board_id=private["board_id"], message=text)
        request = {"session": sid, "board_id": private["board_id"], "limit": 2}
        before = runtime.store.query("SELECT * FROM board_members ORDER BY member, board")
        page = feed(request, human)
        assert {item["board_id"] for item in page["boards"]} == {board, private["board_id"]}
        assert page["has_earlier"] and not page["can_post"]
        assert [item["seq"] for item in page["posts"]] == [2, 3]
        assert page["posts"][-1]["mentions"] == ["all"]
        earlier = feed({**request, "before_seq": 2}, human)
        assert not earlier["has_earlier"] and [post["text"] for post in earlier["posts"]] == ["Plan"]
        with pytest.raises(Refused, match="tree"):
            feed({**request, "session": "other"}, human)
        assert before == runtime.store.query("SELECT * FROM board_members ORDER BY member, board")
        with pytest.raises(Refused, match="memberships"):
            service.command("", "post", board_id=private["board_id"], message="outside")
        assert not runtime.store.has_queued(sid)
        assert len(child.calls) == 1
    finally:
        runtime.stop()
