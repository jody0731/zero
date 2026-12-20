"""A lifecycle edge alone never opens the other direction of a conversation."""

import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

import assembly
from dev.evalkit.scripted import ScriptedModel
from server import agent_scope
from server.main import build_runtime
from server.services import Refused
from test_runtime import run_until_idle, send
from test_subagents import answer, tree_runtime
from test_worktree_server import _init_repo


def test_multicast_is_atomic_scoped_and_replay_safe(tree_runtime, monkeypatch):
    runtime = tree_runtime({"starter": ScriptedModel([answer("ready")])})
    try:
        starter = send(runtime, "starter")["session"]
        run_until_idle(runtime)
        subagents = runtime.services["subagents"]
        monkeypatch.setattr(runtime, "wake", lambda *_: None)
        parent = runtime.harness(starter)
        children = []
        for label in ("A", "B", "C"):
            child, error = subagents.start(starter, parent, label, "fresh", label, 1)
            assert not error
            children.append(child)
        a, b, c = children
        assert subagents.members(a) == [a]
        assert subagents.members(b) == [b]
        assert set(subagents.members(starter)) == {starter, a, b, c}
        assert "outside" in subagents.look(a, b)
        assert "outside" in subagents.send(a, starter, "unguarded")
        assert "outside" in subagents.send(a, c, "unguarded")
        with pytest.raises(Refused, match="outside"):
            agent_scope.fork_source(runtime.store, agent_scope.agent(a), {"fork_from": b})
        outsider = runtime.start_session({"title": "Outside", "source": "cli"})
        assert "outside" in subagents.send(starter, [a, outsider], "incomplete")
        assert not runtime.store.query("SELECT * FROM inbox WHERE id LIKE 'message:%'")

        def multicast(_):
            return subagents.send(starter, [a, b, a], "scoped", idempotency_key="key")

        with ThreadPoolExecutor(max_workers=8) as pool:
            responses = list(pool.map(multicast, range(30)))
        assert set(responses) == {f"Sent to agent {a}, {b}."}
        assert "different" in subagents.send(starter, [a, b], "changed", idempotency_key="key")
        assert "different" in subagents.send(starter, [a, c], "scoped", idempotency_key="key")
        rows = runtime.store.query("SELECT * FROM inbox WHERE id LIKE 'message:%' ORDER BY arrival")
        assert [row["session"] for row in rows] == [a, b]
        for row in rows:
            assert row["id"].startswith(f"message:{starter}:key")
            payload = json.loads(row["payload"])
            assert payload["sender_session"] == starter
            assert payload["text"] == f"[Agent: {starter}]\nscoped"
    finally:
        runtime.stop()


def test_graders_contract_is_admitted_before_work_and_applies_on_the_real_turn(tree_runtime):
    parent = ScriptedModel([answer("ready"), answer("received")])
    grader = ScriptedModel([answer("bad"), answer('{"ok":true}')])
    runtime = tree_runtime({"starter": parent, "grader": grader})
    try:
        starter = send(runtime, "starter")["session"]
        run_until_idle(runtime)
        subagents = runtime.services["subagents"]
        kwargs = (starter, runtime.harness(starter), "Review.", "fresh", "grader", 1)
        for invalid in (
            {"reply_schema": {"type": "wrong"}}, {"tools": ["nonexistent"]},
            {"model": "not-a-route/no"}, {"place": "/"}, {"frame": []},
            {"contacts": ["absent"]}, {"boards": ["absent"]},
        ):
            child, why = subagents.start(*kwargs, **invalid)
            assert not child and why, invalid
            assert runtime.store.session_ids() == {starter}
        child, why = subagents.start(
            *kwargs, frame="Use only the packet.", tools=[],
            reply_schema={"type": "object", "required": ["ok"]},
        )
        assert child and not why
        run_until_idle(runtime)
        assert len(grader.calls) == 2
        assert "Use only the packet." in grader.calls[0][0]["content"]
        assert not runtime.harness(child).tool_schemas()
        assert runtime.read_branch(child)[-1].entry.get("reply")["data"] == {"ok": True}
        assert subagents.look(starter, child)["reply"]["data"] == {"ok": True}
        assert len(parent.calls) == 2
        assert '"ok":true' in str(parent.calls[-1])
    finally:
        runtime.stop()


def test_checkout_translation_rejects_missing_and_external_directories(tmp_path):
    source = tmp_path / "workspace"
    destination = tmp_path / "checkout"
    (source / "code").mkdir(parents=True)
    destination.mkdir()
    original = {"workspace": str(source), "writable_paths": [str(source / "code")]}
    pins = {**original, "ceiling": original}
    with pytest.raises(Refused):
        agent_scope.translate_bounds(pins, source, destination)
    (destination / "code").mkdir()
    result = agent_scope.translate_bounds(pins, source, destination)
    assert result["writable_paths"] == [str(destination / "code")]
    assert result["ceiling"] == {"workspace": str(destination), "writable_paths": result["writable_paths"]}
    assert pins["workspace"] == str(source)
    with pytest.raises(Refused):
        agent_scope.translate_bounds({"writable_paths": [str(tmp_path)]}, source, destination)


def test_fork_can_use_a_new_checkout_and_keep_its_relative_bounds(paths, tmp_path):
    source = tmp_path / "workspace"
    _init_repo(source)
    parent = ScriptedModel([answer("earlier work"), answer("received")])
    child = ScriptedModel([answer("done")])
    def make_session(sid, info, log=None, ask=None):
        return assembly.server_session(
            paths, sid, info, log=log, ask=ask, instructions=None,
            client=child if info["title"] == "Builder" else parent, workspace_writes=True,
        )

    runtime = build_runtime(paths, make_session, model="scripted")
    try:
        sid = send(runtime, "Start", workspace=str(source), mode="workspace")["session"]
        run_until_idle(runtime)
        harness = runtime.harness(sid)
        worker, why = runtime.services["subagents"].start(
            sid, harness, "Work.", {"fork_from": sid, "fork_seq": harness.log.last_seq},
            "Builder", 1, place="worktree:agent-check", writable_paths=[str(source / "sub")],
            frame="Build this.", tools=[],
        )
        assert worker and why is None, why
        run_until_idle(runtime)
        row = runtime.store.session(worker)
        pins = json.loads(row["pins"])
        checkout = Path(row["workspace"])
        assert checkout != source and (checkout / "sub/data.txt").exists()
        assert pins["managed_worktree"]["path"] == str(checkout)
        assert pins["writable_paths"] == pins["ceiling"]["writable_paths"] == [str(checkout / "sub")]
        assert pins["ceiling"]["workspace"] == str(checkout)
        assert runtime.read_header(worker).entry.get("row")["worktree_owner"] is True
        assert str(checkout) in child.calls[0][0]["content"]
        assert "Build this." in child.calls[0][0]["content"]
        assert "earlier work" in str(child.calls[0])
        assert not runtime.harness(worker).tool_schemas()
    finally:
        runtime.stop()


def test_reply_rights_do_not_grant_search_fork_or_ask_access(tree_runtime, monkeypatch):
    runtime = tree_runtime({"starter": ScriptedModel([answer("ready")])})
    try:
        parent = send(runtime, "starter")["session"]
        run_until_idle(runtime)
        service = runtime.services["subagents"]
        boards = runtime.services["boards"]
        monkeypatch.setattr(runtime, "wake", lambda *_: None)
        shared = boards.command(agent_scope.agent(parent), "open", name="Assembly")["board_id"]

        def spawn(name, **options):
            child, error = service.start(parent, runtime.harness(parent), name, "fresh", name, 1, **options)
            assert not error, error
            return child

        a = spawn("A", boards=[shared])
        b = spawn("B", contacts=[a])
        c = spawn("C", boards=[shared])
        blind = spawn("D")
        assert "outside" in service.send(blind, parent, "No approval yet.")
        for left, right in ((b, a), (a, b), (c, a), (a, c), (parent, blind), (blind, parent)):
            assert service.send(left, right, "ping") == f"Sent to agent {right}."
        for target in (b, c):
            assert "outside" in service.look(a, target)
            with pytest.raises(Refused, match="outside"):
                agent_scope.fork_source(runtime.store, agent_scope.agent(a), {"fork_from": target})
            assert "outside" in service.send(a, target, "Answer", ask_id="ask")
        assert "outside" in service.send(a, blind, "No such contact.")
        assert "outside" in service.send(b, c, "No transitive connection.")
        assert service.members(a) == [a]
    finally:
        runtime.stop()


def test_child_identity_and_only_board_are_available_on_first_call(tree_runtime):
    from core import tools

    parent_model = ScriptedModel([answer("ready"), answer("received")])
    reviewer = ScriptedModel([
        {"tools": [("board", {"action": "post", "message": "I joined."})]},
        {"tools": [("board", {"action": "read"})]},
        answer("Reviewed."),
    ])
    runtime = tree_runtime({"starter": parent_model, "Reviewer": reviewer})
    try:
        parent = send(runtime, "starter")["session"]
        run_until_idle(runtime)
        boards = runtime.services["boards"]
        scope = agent_scope.agent(parent)
        shared = boards.command(scope, "open", name="Design")["board_id"]
        child, why = runtime.services["subagents"].start(
            parent, runtime.harness(parent), "Review.", "fresh", "Reviewer", 1,
            boards=[shared], contacts=[parent], frame="Design review",
        )
        assert child and not why
        run_until_idle(runtime)
        system = reviewer.calls[0][0]["content"]
        for text in (f"agent_id: {child}", f"agent:{parent}", f'contacts: ["{parent}"]',
                     "Design review", '"name": "Design"', shared):
            assert text in system, system
        assert "I joined." in str(reviewer.calls[2])
        post, = boards.command(scope, "read", board_id=shared)["posts"]
        assert post["author"] == child and post["text"] == "I joined."
        second = boards.command(scope, "open", name="Another", members=[child])["board_id"]
        context = runtime.harness(child).tool_context
        listing = tools.run("board", {"action": "read"}, context)
        assert {b["board_id"] for b in json.loads(listing.output)["boards"]} == {shared, second}
        assert tools.run("board", {"action": "post", "message": "ambiguous"}, context).failed
        assert not tools.run("board", {"action": "post", "board_id": second, "message": "clear"}, context).failed
        assert len(boards.command(scope, "read", board_id=second)["posts"]) == 1
    finally:
        runtime.stop()


def test_read_only_sibling_reviews_owned_checkout_and_lead_retires_it(paths, tmp_path):
    source = tmp_path / "workspace"
    _init_repo(source)
    lead = ScriptedModel([answer("ready"), answer("noted"), answer("done")])
    builder = ScriptedModel([answer('{"built":true}')])
    reviewer = ScriptedModel([answer("reviewed")])

    def make_session(sid, info, log=None, ask=None):
        client = {"Builder": builder, "Reviewer": reviewer}.get(info["title"], lead)
        return assembly.server_session(
            paths, sid, info, log=log, ask=ask, instructions=None, client=client, workspace_writes=True,
        )

    runtime = build_runtime(paths, make_session, model="scripted")
    try:
        sid = send(runtime, "Start", workspace=str(source), mode="workspace")["session"]
        run_until_idle(runtime)
        agents = runtime.services["subagents"]
        worker, why = agents.start(
            sid, runtime.harness(sid), "Work", "fresh", "Builder", 1, place="worktree",
            reply_schema={"type": "object", "required": ["built"]},
        )
        assert worker, why
        run_until_idle(runtime)
        receipt = agents.look(sid, worker)
        assert receipt["reply"]["data"] == {"built": True}
        checkout = receipt["worktree"]["path"]
        assert receipt["git_state"]["base_sha"] == receipt["worktree"]["base_sha"]
        assert receipt["git_state"]["head_sha"] and not receipt["git_state"]["dirty"]
        args = sid, runtime.harness(sid), "Review", "fresh", "Reviewer", 1
        assert not agents.start(*args, place=checkout, mode="workspace")[0]
        reviewer_id, why = agents.start(*args, place=checkout, mode="readOnly")
        assert reviewer_id, why
        run_until_idle(runtime)
        row = runtime.store.session(reviewer_id)
        assert row["mode"] == "readOnly" and row["workspace"] == checkout
        assert json.loads(row["pins"])["managed_worktree_shared"]
        assert str(checkout) in str(reviewer.calls[0])
        assert "Not archived" in agents.archive(reviewer_id, worker, cleanup=True)
        assert "Archived" in agents.archive(sid, worker, cleanup=True)
        assert not Path(checkout).exists()
    finally:
        runtime.stop()


def test_turn_options_address_one_child_and_validate_before_interrupt(tree_runtime):
    parent = ScriptedModel([answer("ready"), answer("received"), answer("done")])
    child = ScriptedModel([answer("first"), answer('{"result":42}')])
    runtime = tree_runtime({"starter": parent, "worker": child})
    try:
        sid = send(runtime, "starter")["session"]
        run_until_idle(runtime)
        agents = runtime.services["subagents"]
        worker, why = agents.start(sid, runtime.harness(sid), "Begin", "fresh", "worker", 1)
        assert worker, why
        run_until_idle(runtime)
        assert "Not sent" in agents.send(worker, sid, "change", interrupt=True)
        assert "Not sent" in agents.send(sid, worker, "bad", interrupt=True, reply_schema={"type": "bad"})
        options = dict(reply_schema={"type": "object", "required": ["result"]}, mode="readOnly",
                       interrupt=True, idempotency_key="new-turn")
        assert agents.send(sid, worker, "revisit", **options) == f"Sent to agent {worker}."
        run_until_idle(runtime)
        assert agents.look(sid, worker)["reply"]["data"] == {"result": 42}
        assert runtime.store.session(worker)["mode"] == "readOnly"
        assert agents.send(sid, worker, "revisit", **options) == f"Sent to agent {worker}."
        run_until_idle(runtime)
        assert len(child.calls) == 2
    finally:
        runtime.stop()
