"""Comprehensive tests for Z.E.R.O. 7.18.2b session control, idempotency, forks, retuning, ask_policy, usage, and declarative skills."""

import json
import subprocess
import threading
from pathlib import Path

import pytest

import assembly
from components.model.service import ModelService
from components.permissions.service import PermissionsService
from components.session_search.service import SessionSearchService
from components.skills.entries import INVOKED, INVOKED_DECLARATIVE
from components.skills.hooks import Skills
from components.skills.service import SkillsService
from components.subagents.service import SubagentsService
from components.usage.service import UsageService
from components.worktrees.service import WorktreesService
from core import attribution, entries, replay, timeline
from core.asking import PARK
from core.entries import Entry
from sessions.log import LogRecord as Record
from dev.tests.server.test_runtime import ScriptedModel, send
from server.main import build_runtime


def settle(runtime):
    assert runtime.wait(timeout=10.0)
from protocol import version
from server import replies
from server.admission import Message
from server.server import Server
from server.services import Principal, Refused


def _git(repo, *args):
    subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    )


def _init_git_repo(path):
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-b", "main")
    _git(path, "config", "user.email", "test@example.com")
    _git(path, "config", "user.name", "Test User")
    (path / "README.md").write_text("initial\n", encoding="utf-8")
    _git(path, "add", "README.md")
    _git(path, "commit", "-m", "initial commit")


def _write_skill(ws, name, body, *, user_only=False):
    folder = ws / ".agents" / "skills" / name
    folder.mkdir(parents=True, exist_ok=True)
    if not (ws / ".git").exists():
        (ws / ".git").mkdir(exist_ok=True)
    front = [
        "---",
        f"name: {name}",
        f"description: Skill {name} description.",
    ]
    if user_only:
        front.append("disable-model-invocation: true")
    front.append("---")
    (folder / "SKILL.md").write_text("\n".join(front) + "\n\n" + body + "\n", encoding="utf-8")


def _build_full_runtime(paths, ws, models, *, default_model="scripted", workspace_writes=True):
    models_toml = paths.home / "models.toml"
    if models_toml.is_file():
        models_toml.write_text(
            models_toml.read_text(encoding="utf-8").replace("32768", "128000"),
            encoding="utf-8",
        )
    default = ScriptedModel([{"content": "ok"}])

    def make_session(sid, info, log=None, ask=PARK):
        chosen = models.get(sid) or models.get(info.get("title")) or models.get("default") or default
        return assembly.server_session(
            paths,
            sid,
            info,
            log=log,
            ask=ask,
            client=chosen,
            instructions=None,
            workspace=Path(info["workspace"]),
            workspace_writes=workspace_writes,
            limits={"model_retry_seconds": 0},
        )

    make_session.options = {"client": default}
    return build_runtime(
        paths,
        make_session,
        model=default_model,
    )


def _caller(caller_id, label=None):
    return Principal(
        relayed=False,
        actor=attribution.Actor("caller", caller_id, label or caller_id.title()),
    )


def _user(*, relayed=False):
    return Principal(relayed=relayed, actor=attribution.DEFAULT_USER_ACTOR)


def test_caller_scoped_idempotency_across_verbs(paths, tmp_path):
    """Distinct callers reuse the same request_id without colliding; same caller replays
    idempotently and fails closed on mismatched payload across all mutating verbs."""
    ws = tmp_path / "ws_idemp"
    ws.mkdir()
    runtime = _build_full_runtime(
        paths,
        ws,
        {"default": ScriptedModel([{"content": f"reply-{i}"} for i in range(20)])},
    )
    server = Server(runtime, paths)
    runtime.start()
    try:
        alice = _caller("alice")
        bob = _caller("bob")
        human = _user()

        # 1. session/start: alice, bob, and human all use id="start-1".
        s_alice = server.reply_to("session/start", {"message": "session/start", "id": "start-1", "title": "Alice", "source": "mcp", "workspace": str(ws)},
            version.PROTOCOL,
            principal=alice,
        )
        s_bob = server.reply_to("session/start", {"message": "session/start", "id": "start-1", "title": "Bob", "source": "mcp", "workspace": str(ws)},
            version.PROTOCOL,
            principal=bob,
        )
        s_human = server.reply_to("session/start", {"message": "session/start", "id": "start-1", "title": "Human", "source": "cli", "workspace": str(ws)},
            version.PROTOCOL,
            principal=human,
        )
        assert s_alice["ok"] and s_bob["ok"] and s_human["ok"]
        assert len({s_alice["session"], s_bob["session"], s_human["session"]}) == 3

        # Same caller exact replay returns original receipt without creating a 4th session.
        s_alice_replay = server.reply_to("session/start", {"message": "session/start", "id": "start-1", "title": "Alice", "source": "mcp", "workspace": str(ws)},
            version.PROTOCOL,
            principal=alice,
        )
        assert s_alice_replay["ok"] is True
        assert s_alice_replay["session"] == s_alice["session"]
        assert s_alice_replay.get("replayed") is True
        assert len(runtime.store.session_ids()) == 3

        # Same caller different payload fails closed.
        s_alice_bad = server.reply_to("session/start", {"message": "session/start", "id": "start-1", "title": "Alice Changed", "source": "mcp", "workspace": str(ws)},
            version.PROTOCOL,
            principal=alice,
        )
        assert s_alice_bad["ok"] is False

        # 2. session/submit: alice and bob both submit id="turn-1" to their sessions AND to the same session.
        sub_alice = server.reply_to("session/submit", {
                "message": "session/submit",
                "id": "turn-1",
                "session": s_alice["session"],
                "text": "hello from alice",
                "source": "mcp",
            },
            version.PROTOCOL,
            principal=alice,
        )
        assert sub_alice["ok"] and sub_alice["admitted"] is True
        settle(runtime)

        sub_bob_same_session = server.reply_to("session/submit", {
                "message": "session/submit",
                "id": "turn-1",
                "session": s_alice["session"],
                "text": "hello from bob",
                "source": "mcp",
            },
            version.PROTOCOL,
            principal=bob,
        )
        assert sub_bob_same_session["ok"] and sub_bob_same_session["admitted"] is True
        settle(runtime)

        # Replay of alice's turn-1 returns original ack without duplicating turns.
        before_count = len(runtime.read_branch(s_alice["session"]))
        sub_alice_replay = server.reply_to("session/submit", {
                "message": "session/submit",
                "id": "turn-1",
                "session": s_alice["session"],
                "text": "hello from alice",
                "source": "mcp",
            },
            version.PROTOCOL,
            principal=alice,
        )
        assert sub_alice_replay["ok"] and sub_alice_replay["admitted"] is False
        assert len(runtime.read_branch(s_alice["session"])) == before_count

        # Mismatched payload for alice's turn-1 fails closed.
        sub_alice_mismatch = server.reply_to("session/submit", {
                "message": "session/submit",
                "id": "turn-1",
                "session": s_alice["session"],
                "text": "different text",
                "source": "mcp",
            },
            version.PROTOCOL,
            principal=alice,
        )
        assert sub_alice_mismatch["ok"] is False

        # session/deliveries scopes status per caller.
        deliv_alice = server.reply_to("session/deliveries", {"message": "session/deliveries", "session": s_alice["session"], "ids": ["turn-1"]},
            version.PROTOCOL,
            principal=alice,
        )
        deliv_human = server.reply_to("session/deliveries", {"message": "session/deliveries", "session": s_alice["session"], "ids": ["turn-1"]},
            version.PROTOCOL,
            principal=human,
        )
        assert deliv_alice["deliveries"] == {"turn-1": "done"}
        assert deliv_human["deliveries"] == {}

        # 3. session/set and session/fork: alice and bob both reuse id="set-1" and id="fork-1".
        set_alice = server.reply_to("session/set", {"message": "session/set", "id": "set-1", "session": s_alice["session"], "mode": "readOnly", "source": "mcp"},
            version.PROTOCOL,
            principal=alice,
        )
        set_bob = server.reply_to("session/set", {"message": "session/set", "id": "set-1", "session": s_bob["session"], "mode": "workspace", "source": "mcp"},
            version.PROTOCOL,
            principal=bob,
        )
        assert set_alice["ok"] and set_bob["ok"]
        assert set_alice["effective_pins"]["mode"] == "readOnly"
        assert set_bob["effective_pins"]["mode"] == "workspace"

        fork_alice = server.reply_to("session/fork", {"message": "session/fork", "id": "fork-1", "session": s_alice["session"], "source": "mcp"},
            version.PROTOCOL,
            principal=alice,
        )
        fork_bob = server.reply_to("session/fork", {"message": "session/fork", "id": "fork-1", "session": s_alice["session"], "source": "mcp"},
            version.PROTOCOL,
            principal=bob,
        )
        assert fork_alice["ok"] and fork_bob["ok"]
        assert fork_alice["session"]["id"] != fork_bob["session"]["id"]
        fork_alice_replay = server.reply_to("session/fork", {"message": "session/fork", "id": "fork-1", "session": s_alice["session"], "source": "mcp"},
            version.PROTOCOL,
            principal=alice,
        )
        assert fork_alice_replay["session"]["id"] == fork_alice["session"]["id"]
        assert fork_alice_replay.get("replayed") is True

        # 4. session/stop: alice and bob both reuse id="stop-1".
        stop_alice = server.reply_to("session/stop", {"message": "session/stop", "id": "stop-1", "session": s_alice["session"], "source": "mcp"},
            version.PROTOCOL,
            principal=alice,
        )
        stop_bob = server.reply_to("session/stop", {"message": "session/stop", "id": "stop-1", "session": s_bob["session"], "source": "mcp"},
            version.PROTOCOL,
            principal=bob,
        )
        assert stop_alice["ok"] and stop_bob["ok"]
    finally:
        runtime.stop(2)


def test_atomic_fork_submit_with_worktree_and_idempotent_replay(paths, tmp_path):
    """Atomic fork_session_id + fork_seq + worktree=True commits in one transaction and replays cleanly."""
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    runtime = _build_full_runtime(
        paths,
        repo,
        {"default": ScriptedModel([{"content": "parent turn"}, {"content": "fork turn 1"}, {"content": "fork turn 2"}])},
    )
    server = Server(runtime, paths)
    runtime.start()
    try:
        alice = _caller("alice")
        bob = _caller("bob")
        start = server.reply_to("session/submit", {
                "message": "session/submit",
                "id": "p-turn-1",
                "text": "parent hello",
                "workspace": str(repo),
                "source": "mcp",
            },
            version.PROTOCOL,
            principal=alice,
        )
        assert start["ok"]
        parent_sid = start["session"]
        settle(runtime)
        t1_end = runtime.read_branch(parent_sid)[-1].seq

        req = {
            "message": "session/submit",
            "id": "fork-wt-1",
            "fork_session_id": parent_sid,
            "fork_seq": t1_end,
            "worktree": True,
            "text": "fork work",
            "source": "mcp",
        }
        res1 = server.reply_to("session/submit", {"message": "session/submit", **req}, version.PROTOCOL, principal=alice)
        assert res1["ok"] and res1["admitted"] is True
        child_sid = res1["session"]
        assert child_sid != parent_sid
        settle(runtime)

        read_child = server.reply_to("session/read", {"message": "session/read", "session": child_sid}, version.PROTOCOL, principal=alice,
        )
        assert read_child["worktree"] is not None
        wt_path = Path(read_child["worktree"]["path"])
        assert wt_path.is_dir()

        # Replaying exact request for alice returns original session with zero extra worktrees.
        wt_dirs_before = sorted(p.name for p in paths.worktrees.iterdir())
        res1_replay = server.reply_to("session/submit", {"message": "session/submit", **req}, version.PROTOCOL, principal=alice)
        assert res1_replay["ok"] and res1_replay["admitted"] is False
        assert res1_replay["session"] == child_sid
        assert sorted(p.name for p in paths.worktrees.iterdir()) == wt_dirs_before

        # Distinct caller bob using the same id gets an independent forked session and worktree.
        res_bob = server.reply_to("session/submit", {"message": "session/submit", **req}, version.PROTOCOL, principal=bob)
        assert res_bob["ok"] and res_bob["admitted"] is True
        assert res_bob["session"] != child_sid
        settle(runtime)
        assert len(list(paths.worktrees.iterdir())) == 2
    finally:
        runtime.stop(2)


def test_inclusive_fork_seq_and_session_search_non_leak_chained(paths, tmp_path):
    """Inclusive fork_seq copies strictly <= fork_seq and session_search never leaks
    post-fork sibling turns across single or chained forks."""
    ws = tmp_path / "ws_fork_search"
    ws.mkdir()
    runtime = _build_full_runtime(
        paths,
        ws,
        {
            "default": ScriptedModel([
                {"content": "ALPHA_SECRET_T1"},
                {"content": "BETA_POST_FORK_T2"},
                {"content": "GAMMA_CHILD_T3"},
            ])
        },
    )
    server = Server(runtime, paths)
    runtime.start()
    try:
        parent_sid = send(runtime, "turn one alpha", workspace=str(ws))["session"]
        settle(runtime)
        t1_end = runtime.read_branch(parent_sid)[-1]
        assert entries.has(t1_end.entry, "turn_end")

        send(runtime, "turn two beta", session=parent_sid)
        settle(runtime)

        # Combining exclusive seq and inclusive fork_seq fails closed.
        bad_both = server.reply_to("session/fork", {"message": "session/fork", "id": "f-both", "session": parent_sid, "seq": 2, "fork_seq": t1_end.seq, "source": "cli"},
            version.PROTOCOL,
        )
        assert bad_both["ok"] is False

        # Inclusive fork_seq inside a turn (at the user record before turn_end) fails closed.
        t1_user = next(r for r in runtime.read_branch(parent_sid) if entries.has(r.entry, "user_message"))
        bad_mid = server.reply_to("session/fork", {"message": "session/fork", "id": "f-mid", "session": parent_sid, "fork_seq": t1_user.seq, "source": "cli"},
            version.PROTOCOL,
        )
        assert bad_mid["ok"] is False

        # Inclusive fork at t1_end copies strictly <= t1_end.seq.
        forked = server.reply_to("session/fork", {"message": "session/fork", "id": "f-ok", "session": parent_sid, "fork_seq": t1_end.seq, "source": "cli"},
            version.PROTOCOL,
        )
        assert forked["ok"] is True
        child_sid = forked["session"]["id"]
        child_records = runtime.read_branch(child_sid)
        assert child_records[-1].seq == t1_end.seq
        fork_meta = child_records[0].entry.get("forked_from")
        assert fork_meta["ancestor_cutoffs"][parent_sid] == t1_end.seq
        assert fork_meta["ancestor_cutoff_ids"][parent_sid] == t1_end.entry.id

        # session_search from child sees ALPHA_SECRET_T1 and NEVER leaks BETA_POST_FORK_T2.
        search_svc = runtime.services["session_search"]
        alpha_hits = search_svc.find(query="ALPHA_SECRET_T1", asking=child_sid)["sessions"]
        beta_hits = search_svc.find(query="BETA_POST_FORK_T2", asking=child_sid)["sessions"]
        assert any("ALPHA_SECRET_T1" in str(h) for h in alpha_hits)
        assert beta_hits == []

        # Child runs Turn 3 ("GAMMA_CHILD_T3"), then grandchild forks via session/start at t1_end.seq.
        send(runtime, "turn three gamma", session=child_sid)
        settle(runtime)
        grandchild_reply = server.reply_to(
            "session/start",
            {
                "message": "session/start",
                "id": "gc-start",
                "title": "Grandchild",
                "source": "cli",
                "fork_session_id": child_sid,
                "fork_seq": t1_end.seq,
            },
            version.PROTOCOL,
        )
        assert grandchild_reply["ok"] is True
        grandchild_sid = grandchild_reply["session"]
        assert any(
            "ALPHA_SECRET_T1" in str(h)
            for h in search_svc.find(query="ALPHA_SECRET_T1", asking=grandchild_sid)["sessions"]
        )
        assert search_svc.find(query="BETA_POST_FORK_T2", asking=grandchild_sid)["sessions"] == []
        assert search_svc.find(query="GAMMA_CHILD_T3", asking=grandchild_sid)["sessions"] == []
    finally:
        runtime.stop(2)


def test_continue_expected_seq_optimistic_concurrency(paths, tmp_path):
    """session/continue enforces expected_seq under state.lock, leaves idempotency unconsumed
    on seq_advanced, and replays idempotently once admitted."""
    ws = tmp_path / "ws_cont"
    ws.mkdir()
    entered = threading.Event()
    release = threading.Event()

    class StopThenAnswer(ScriptedModel):
        def take(self, api, model, shown, options, kind, stream):
            if not entered.is_set():
                entered.set()
                release.wait(10.0)
            return super().take(api, model, shown, options, kind, stream)

    model = StopThenAnswer([
        {"content": "interrupted"},
        {"content": "continued ok"},
        {"content": "continued ok"},
    ])
    runtime = _build_full_runtime(paths, ws, {"default": model})
    server = Server(runtime, paths)
    runtime.start()
    try:
        sid = send(runtime, "work to stop", workspace=str(ws))["session"]
        assert entered.wait(5.0)
        stop_thread = threading.Thread(
            target=lambda: runtime.stop_turn(sid, "stop-c1", "cli"),
        )
        stop_thread.start()
        deadline = threading.Event()
        while not (runtime.state(sid).running and runtime.state(sid).running[0].stop.is_set()):
            deadline.wait(0.01)
        release.set()
        stop_thread.join(5.0)
        settle(runtime)

        records_before = runtime.read_branch(sid)
        current_seq = records_before[-1].seq
        inbox_before = len(runtime.store.rows(sid))

        # Stale expected_seq returns seq_advanced with unseen events and 0 mutations.
        stale = server.reply_to("session/continue", {"message": "session/continue", "id": "cont-1", "session": sid, "source": "cli", "expected_seq": 0},
            version.PROTOCOL,
        )
        assert stale["ok"] is True
        assert stale["status"] == "seq_advanced"
        assert stale["current_seq"] == current_seq
        assert len(stale["events"]) >= 1
        assert len(runtime.store.rows(sid)) == inbox_before
        assert len(runtime.read_branch(sid)) == len(records_before)

        # Same id "cont-1" was NOT consumed by seq_advanced and succeeds with matching expected_seq.
        matched = server.reply_to("session/continue", {"message": "session/continue", "id": "cont-1", "session": sid, "source": "cli", "expected_seq": current_seq},
            version.PROTOCOL,
        )
        assert matched["ok"] is True
        assert matched["admitted"] is True
        settle(runtime)
        assert runtime.read_branch(sid)[-1].entry.get("answer") == "continued ok"

        # Replaying "cont-1" after admission returns the original ack even though seq advanced.
        replayed = server.reply_to("session/continue", {"message": "session/continue", "id": "cont-1", "session": sid, "source": "cli", "expected_seq": current_seq},
            version.PROTOCOL,
        )
        assert replayed["ok"] is True
        assert replayed["admitted"] is False
        assert replayed["session"] == sid
    finally:
        release.set()
        runtime.stop(2)


@pytest.mark.parametrize("mode", ["readOnly", "workspace"])
def test_retune_checks_retained_paths_before_commit_and_at_queue_delivery(paths, tmp_path, monkeypatch, mode):
    ws = tmp_path / "project"
    custody = ws / "credentials"
    custody.mkdir(parents=True)
    monkeypatch.setenv("ZERO_CUSTODY_DIR", str(custody))
    runtime = _build_full_runtime(paths, ws, {})
    runtime.start()
    try:
        sid = runtime.start_session({
            "title": "Lead", "source": "cli", "workspace": str(ws), "mode": "full",
        })
        request = {"mode": mode}
        queued, check = runtime.prepare_continuation_updates(sid, request, {})
        validated = runtime.validate_continuation_for_turn(sid, queued)
        runtime.set_session(sid, writable_paths=[str(custody)])
        before = runtime.store.session(sid)
        with pytest.raises(Refused, match="protected folder"):
            runtime.set_session(sid, mode=mode)
        with pytest.raises(Refused, match="protected folder"):
            runtime.prepare_continuation_updates(sid, request, {})
        with pytest.raises(Refused, match="protected folder"):
            check()
        state = runtime.state(sid)
        with state.lock, pytest.raises(Refused, match="changed during continuation"):
            runtime.apply_continuation_overrides(sid, queued, validated=validated, state=state)
        assert runtime.store.session(sid) == before
        assert runtime.harness(sid).tool_context["sandbox"].writable_paths == (custody,)
        if mode == "workspace":
            child, reason = runtime.harness(sid).tool_context["session_subagents"].start(
                "Inspect", "fresh", "Child", mode=mode,
            )
            assert child is None and "protected folder" in reason
        changed = runtime.set_session(sid, mode=mode, writable_paths=[])
        assert changed["effective_pins"]["mode"] == mode
        assert changed["effective_pins"]["writable_paths"] == []
    finally:
        runtime.stop(2)


@pytest.mark.parametrize("restart", [False, True])
def test_active_delegation_keeps_turn_authority_after_next_turn_downgrade(paths, tmp_path, restart):
    from core import tools

    ws = tmp_path / "project"
    ws.mkdir()
    entered, release = threading.Event(), threading.Event()

    class HoldAnswer(ScriptedModel):
        def take(self, *args, **kwargs):
            entered.set()
            assert release.wait(15)
            return super().take(*args, **kwargs)

    held = HoldAnswer([{"content": "Done."}])
    pause = ScriptedModel([{"tools": [("ask", {"question": "Continue?"})]}])
    runtime = _build_full_runtime(paths, ws, {"Lead": pause if restart else held})
    runtime.start()
    try:
        sid = runtime.start_session({
            "source": "cli", "title": "Lead", "workspace": str(ws), "mode": "full",
            "network": "off", "writable_paths": [],
        })
        send(runtime, "Begin", session=sid)
        if restart:
            settle(runtime)
            ask = runtime.store.open_ask(sid)
            assert ask and json.loads(ask["turn_pins"])["writable_paths"] == []
        else:
            assert entered.wait(5)
        change = runtime.set_session(sid, mode="readOnly", network="on", writable_paths=None)
        assert change["next_turn"] and change["effective_pins"]["writable_paths"] is None
        if restart:
            runtime.stop(2)
            runtime.store.close()
            runtime = _build_full_runtime(paths, ws, {"Lead": held})
            runtime.start()
            send(runtime, "Continue", session=sid, reply_to=ask["id"])
            assert entered.wait(5)
        ctx = runtime.state(sid).harness.tool_context
        assert ctx["sandbox"].writable_paths == ()
        child, problem = ctx["session_subagents"].start("Check", "fresh", "Child")
        assert child and problem is None, problem
        row = runtime.store.session(child)
        pins = json.loads(row["pins"])
        assert (row["mode"], row["network"]) == ("full", "off")
        assert pins["writable_paths"] == pins["ceiling"]["writable_paths"] == []
        assert pins["ceiling"]["mode"] == "full"
        assert pins["ceiling"]["network"] == "off"
        narrowed, problem = ctx["session_subagents"].start("Check", "fresh", "Also offline", network="on")
        assert narrowed and problem is None
        sibling = runtime.store.session(narrowed)
        assert sibling["network"] == "off"
        assert json.loads(sibling["pins"])["ceiling"] == pins["ceiling"]
    finally:
        release.set()
        runtime.stop(5)


def test_live_session_set_retuning_mid_turn_and_effective_pins(paths, tmp_path):
    """Live session/set updates all tunable fields atomically at next turn boundary without
    corrupting an active turn, and effective_pins reflects actual settings."""
    ws = tmp_path / "ws_retune"
    sub = ws / "allowed"
    sub.mkdir(parents=True)
    _write_skill(ws, "alpha", "Alpha instructions.")
    entered = threading.Event()
    release = threading.Event()

    class HoldFirstTurn(ScriptedModel):
        def take(self, api, model, shown, options, kind, stream):
            if not entered.is_set():
                entered.set()
                release.wait(10.0)
            return super().take(api, model, shown, options, kind, stream)

    # Turn 1 answers normally; Turn 2 attempts an approval-needing command under return_to_caller.
    model = HoldFirstTurn([
        {"content": "turn 1 ok"},
        {"tools": [("run_command", {"command": "echo hi", "outside_sandbox": True})]},
    ])
    runtime = _build_full_runtime(paths, ws, {"default": model})
    server = Server(runtime, paths)
    runtime.start()
    try:
        sid = send(runtime, "first turn", workspace=str(ws), mode="workspace", network="off")["session"]
        assert entered.wait(5.0)

        # Retune while Turn 1 is active: policy pins + switchables queue for next turn.
        retuned = server.reply_to("session/set", {"message": "session/set",
                "id": "retune-1",
                "session": sid,
                "effort": "low",
                "mode": "workspace",
                "network": "on",
                "subagents": False,
                "subagent_model": "scripted",
                "subagent_effort": "low",
                "ask_policy": "return_to_caller",
                "budget_weighted_tokens": 50000,
                "timeout_seconds": 45,
                "skills": ["alpha"],
                "writable_paths": [str(sub)],
                "source": "cli",
            },
            version.PROTOCOL,
        )
        assert retuned["ok"] is True
        assert retuned["next_turn"] is True
        pins = retuned["effective_pins"]
        assert pins["effort"] == "low"
        assert pins["model_pin"] == "scripted"
        assert pins["mode"] == "workspace"
        assert pins["network"] == "on"
        assert pins["subagents"] is False
        assert pins["subagent_model"] == "scripted"
        assert pins["subagent_effort"] == "low"
        assert pins["ask_policy"] == "return_to_caller"
        assert pins["budget_weighted_tokens"] == 50000
        assert pins["timeout_seconds"] == 45.0
        assert pins["skills"] == ["alpha"]
        assert pins["writable_paths"] == [str(sub.resolve())]

        # Conflicting effort and thinking_effort fails closed.
        conflict = server.reply_to("session/set", {"message": "session/set",
                "id": "retune-conflict",
                "session": sid,
                "effort": "low",
                "thinking_effort": "high",
                "source": "cli",
            },
            version.PROTOCOL,
        )
        assert conflict["ok"] is False

        # Finish Turn 1 cleanly (uncorrupted).
        release.set()
        settle(runtime)
        assert runtime.read_branch(sid)[-1].entry.get("answer") == "turn 1 ok"

        # Turn 2 picks up ask_policy="return_to_caller" cleanly at the turn boundary.
        send(runtime, "run command", session=sid)
        settle(runtime)
        read_after = server.reply_to("session/read", {"message": "session/read", "session": sid}, version.PROTOCOL)
        assert read_after["effective_pins"]["ask_policy"] == "return_to_caller"
        assert read_after["pending_ask"] is not None, [
            (r["seq"], r["entry"]["type"], r["entry"].get("fields"))
            for r in read_after["records"][-4:]
        ]
        assert read_after["pending_ask"]["tool"] == "run_command"
        assert runtime.store.session(sid)["state"] == "idle"
        assert runtime.store.open_ask(sid) is None
    finally:
        release.set()
        runtime.stop(2)


def test_model_pin_fail_closed_before_commit_and_no_fallback(paths, tmp_path, monkeypatch):
    """An explicit pin fails closed before creating sessions/worktrees on unresolved model,
    missing credentials, or unsupported effort, and disables spare_model() fallback."""
    repo = tmp_path / "repo_strict"
    _init_git_repo(repo)
    runtime = _build_full_runtime(
        paths,
        repo,
        {"default": ScriptedModel([{"content": "ok"}])},
    )
    server = Server(runtime, paths)
    runtime.start()
    try:
        for action in ("session/start", "session/submit"):
            blank = server.reply_to(
                action,
                {
                    "message": action, "id": action + "-blank", "source": "cli",
                    "title": "Blank", "model": "", "workspace": str(repo), "worktree": True,
                    **({"text": "hi"} if action == "session/submit" else {}),
                },
                version.PROTOCOL,
            )
            assert not blank["ok"]
            assert not runtime.store.session_ids()
            assert not paths.worktrees.exists() or not list(paths.worktrees.iterdir())

        # Unknown routes and efforts also fail before allocating a managed checkout.
        bad_start = server.reply_to("session/start", {"message": "session/start",
                "id": "strict-bad-1",
                "title": "Bad",
                "source": "cli",
                "workspace": str(repo),
                "model": "no_such_provider/no_such_model",
                "worktree": True,
            },
            version.PROTOCOL,
        )
        assert bad_start["ok"] is False
        assert not runtime.store.session_ids()
        assert not paths.worktrees.exists() or list(paths.worktrees.iterdir()) == []

        bad_submit = server.reply_to("session/submit", {
                "message": "session/submit",
                "id": "strict-bad-2",
                "text": "hi",
                "source": "cli",
                "workspace": str(repo),
                "model": "no_such_provider/no_such_model",
                "worktree": True,
            },
            version.PROTOCOL,
        )
        assert bad_submit["ok"] is False
        assert not runtime.store.session_ids()
        assert not paths.worktrees.exists() or list(paths.worktrees.iterdir()) == []

        from components.model import features as model_features

        monkeypatch.setattr(
            model_features,
            "effort_support",
            lambda model, server, effort, tools=True: False if effort == "xhigh" else True,
        )
        bad_effort = server.reply_to("session/start", {"message": "session/start",
                "id": "strict-bad-effort",
                "title": "BadEffort",
                "source": "cli",
                "workspace": str(repo),
                "model": "scripted",
                "effort": "xhigh",
                "worktree": True,
            },
            version.PROTOCOL,
        )
        assert bad_effort["ok"] is False
        assert "Available efforts" in str(bad_effort)
        assert not runtime.store.session_ids()

        ok_start = server.reply_to("session/start", {"message": "session/start",
                "id": "strict-ok-1",
                "title": "StrictOK",
                "source": "cli",
                "workspace": str(repo),
                "model": "scripted",
                "effort": "low",
            },
            version.PROTOCOL,
        )
        assert ok_start["ok"] is True
        sid = ok_start["session"]

        # A rejected switch leaves the verified effort intact.
        bad_set = server.reply_to("session/set", {"message": "session/set", "id": "strict-set-bad", "session": sid, "effort": "xhigh", "source": "cli"},
            version.PROTOCOL,
        )
        assert bad_set["ok"] is False
        assert runtime.effective_pins(sid)["effort"] == "low"

        # Harness built has fallback disabled (spare_model() is None).
        harness = assembly.server_session(
            paths,
            sid,
            runtime.store.session(sid),
            client=ScriptedModel([{"content": "ok"}]),
            fallback_model="scripted-spare",
            fallback_client=ScriptedModel([{"content": "spare"}]),
            instructions=None,
            workspace=repo,
        )
        assert harness.fallback is None
        assert harness.spare_model() is None
    finally:
        runtime.stop(2)


def test_ask_policy_return_to_caller_vs_park_for_user_and_deny(paths, tmp_path):
    """return_to_caller settles approval asks as blocked_on_approval with state=idle and
    structured pending_ask, closes dangling tool calls cleanly, preserves park_for_user,
    and keeps Deny refusals as normal tool denials."""
    ws = tmp_path / "ws_ask"
    ws.mkdir()

    # 1. return_to_caller: approval-needing call settles as blocked_on_approval, next turn runs cleanly.
    rtc_model = ScriptedModel([
        {"tools": [("run_command", {"command": "echo zero_need_approval_probe", "outside_sandbox": True})]},
        {"content": "continued cleanly after caller handled approval"},
    ])
    # 2. park_for_user: approval-needing call parks human ask in state=waiting.
    park_model = ScriptedModel([
        {"tools": [("run_command", {"command": "echo zero_human_ask_probe", "outside_sandbox": True})]},
    ])
    # 3. Deny confinement refusal under return_to_caller stays a normal tool denial.
    deny_model = ScriptedModel([
        {"tools": [("write_file", {"path": str(ws / "nope.txt"), "content": "x"})]},
        {"content": "acknowledged denial"},
    ])
    runtime = _build_full_runtime(
        paths,
        ws,
        {"RTC": rtc_model, "Park": park_model, "DenyCase": deny_model},
    )
    server = Server(runtime, paths)
    runtime.start()
    try:
        # Case 1: return_to_caller
        rtc_res = server.reply_to("session/submit", {
                "message": "session/submit",
                "id": "rtc-1",
                "title": "RTC",
                "text": "run shell",
                "workspace": str(ws),
                "mode": "workspace",
                "ask_policy": "return_to_caller",
                "source": "mcp",
            },
            version.PROTOCOL,
            principal=_caller("agent"),
        )
        assert rtc_res["ok"]
        rtc_sid = rtc_res["session"]
        settle(runtime)

        assert runtime.store.session(rtc_sid)["state"] == "idle"
        assert runtime.store.open_ask(rtc_sid) is None
        end_rec = runtime.read_branch(rtc_sid)[-1]
        assert end_rec.entry.get("outcome") == "blocked_on_approval"
        pending_ask = end_rec.entry.get("pending_ask")
        assert pending_ask["tool"] == "run_command"
        assert pending_ask["call_id"]
        assert "zero_need_approval_probe" in pending_ask["command"]
        assert isinstance(pending_ask["choices"], (list, tuple)) and pending_ask["choices"]

        read_rtc = server.reply_to("session/read", {"message": "session/read", "session": rtc_sid}, version.PROTOCOL)
        assert read_rtc["pending_ask"]["call_id"] == pending_ask["call_id"]

        # Next turn runs cleanly (dangling tool call was closed) and clears pending_ask.
        rtc_next = server.reply_to("session/submit", {
                "message": "session/submit",
                "id": "rtc-2",
                "session": rtc_sid,
                "text": "proceed without running it",
                "source": "mcp",
            },
            version.PROTOCOL,
            principal=_caller("agent"),
        )
        assert rtc_next["ok"]
        settle(runtime)
        read_rtc_after = server.reply_to("session/read", {"message": "session/read", "session": rtc_sid}, version.PROTOCOL)
        assert read_rtc_after["pending_ask"] is None
        assert runtime.read_branch(rtc_sid)[-1].entry.get("outcome") == "answered"

        # Case 2: park_for_user preserves human waiting ask.
        park_res = server.reply_to("session/submit", {
                "message": "session/submit",
                "id": "park-1",
                "title": "Park",
                "text": "run shell",
                "workspace": str(ws),
                "mode": "workspace",
                "ask_policy": "park_for_user",
                "source": "cli",
            },
            version.PROTOCOL,
        )
        assert park_res["ok"]
        park_sid = park_res["session"]
        settle(runtime)
        assert runtime.store.session(park_sid)["state"] == "waiting"
        assert runtime.store.open_ask(park_sid) is not None

        # Case 3: Deny confinement refusal stays a normal tool denial (NOT blocked_on_approval).
        deny_res = server.reply_to("session/submit", {
                "message": "session/submit",
                "id": "deny-1",
                "title": "DenyCase",
                "text": "try writing in readOnly",
                "workspace": str(ws),
                "mode": "readOnly",
                "ask_policy": "return_to_caller",
                "source": "mcp",
            },
            version.PROTOCOL,
            principal=_caller("agent"),
        )
        assert deny_res["ok"]
        deny_sid = deny_res["session"]
        settle(runtime)
        deny_end = runtime.read_branch(deny_sid)[-1]
        assert deny_end.entry.get("outcome") == "answered"
        assert deny_end.entry.get("pending_ask") is None
        assert deny_end.entry.get("answer") == "acknowledged denial"
    finally:
        runtime.stop(2)


def test_always_on_turn_usage_receipts_and_opt_in_budget(paths, tmp_path):
    """Every settled turn_end carries usage telemetry even without budgets, surfaced on
    session/read, while opt-in budget_weighted_tokens enforces deterministically."""
    ws = tmp_path / "ws_usage"
    ws.mkdir()
    plain_model = ScriptedModel([
        {"content": "done", "prompt_tokens": 120, "cached_tokens": 40, "completion_tokens": 30},
    ])
    budget_model = ScriptedModel([
        {
            "tools": [("read_file", {"path": str(ws / "f.txt")})],
            "prompt_tokens": 200,
            "cached_tokens": 0,
            "completion_tokens": 50,
        },
        {"content": "should not run"},
    ])
    (ws / "f.txt").write_text("hello\n", encoding="utf-8")
    runtime = _build_full_runtime(
        paths,
        ws,
        {"Plain": plain_model, "Budgeted": budget_model},
    )
    server = Server(runtime, paths)
    runtime.start()
    try:
        # No budget set: usage receipt is still always populated on turn_end and session/read.
        sid = send(runtime, "hello", title="Plain", workspace=str(ws))["session"]
        settle(runtime)
        end = runtime.read_branch(sid)[-1]
        usage = end.entry.get("usage")
        assert usage is not None
        assert usage["input_tokens"] == 120
        assert usage["cached_tokens"] == 40
        assert usage["output_tokens"] == 30
        assert isinstance(usage["weighted_tokens"], (int, float))
        assert usage["weighted_tokens"] > 0
        assert isinstance(usage["elapsed_seconds"], (int, float))
        assert usage["elapsed_seconds"] >= 0

        read_reply = server.reply_to("session/read", {"message": "session/read", "session": sid}, version.PROTOCOL)
        assert read_reply["usage"] == dict(usage)

        # Opt-in budget_weighted_tokens stops deterministically and still records usage.
        b_res = server.reply_to("session/submit", {
                "message": "session/submit",
                "id": "b-1",
                "title": "Budgeted",
                "text": "read file",
                "workspace": str(ws),
                "mode": "readOnly",
                "budget_weighted_tokens": 10,
                "source": "cli",
            },
            version.PROTOCOL,
        )
        assert b_res["ok"]
        b_sid = b_res["session"]
        settle(runtime)
        b_end = runtime.read_branch(b_sid)[-1]
        assert b_end.entry.get("outcome") == "budget_exceeded"
        assert b_end.entry.get("usage")["input_tokens"] == 200
        assert b_end.entry.get("usage")["output_tokens"] == 50
    finally:
        runtime.stop(2)


def test_declarative_skills_system_passage_dedup_fail_closed_and_compaction(paths, tmp_path):
    """Declarative skills=[...] fails closed listing installed skills, projects via
    system_passage (origin=system, 0 user-role framing), deduplicates per session,
    survives compaction, and blocks forged model/tool skill entries."""
    repo = tmp_path / "repo_skills"
    _init_git_repo(repo)
    _write_skill(repo, "alpha", "Follow Alpha rule strictly.")
    _write_skill(repo, "beta", "Follow Beta rule strictly.", user_only=True)

    model = ScriptedModel([{"content": "turn 1 done"}, {"content": "turn 2 done"}])
    runtime = _build_full_runtime(paths, repo, {"default": model})
    server = Server(runtime, paths)
    runtime.start()
    try:
        # 1. Unknown skill fails closed listing installed skills, creating 0 sessions/worktrees.
        bad = server.reply_to(
            "session/submit",
            {
                "message": "session/submit",
                "id": "sk-bad",
                "text": "hello",
                "workspace": str(repo),
                "skills": ["does-not-exist"],
                "worktree": True,
                "source": "cli",
            },
            version.PROTOCOL,
        )
        assert bad["ok"] is False
        assert "alpha" in bad["error"]
        assert "beta" in bad["error"]
        assert not runtime.store.session_ids()
        assert not paths.worktrees.exists() or list(paths.worktrees.iterdir()) == []

        # 2. Valid skills=["alpha"] attaches loaded_by="declarative" and projects as system_passage.
        ok1 = server.reply_to(
            "session/submit",
            {
                "message": "session/submit",
                "id": "sk-ok-1",
                "text": "task one",
                "workspace": str(repo),
                "skills": ["alpha"],
                "source": "cli",
            },
            version.PROTOCOL,
        )
        assert ok1["ok"]
        sid = ok1["session"]
        settle(runtime)

        records = runtime.read_branch(sid)
        user_rec = next(r for r in records if entries.has(r.entry, "user_message"))
        invoked_children = [e for e in (user_rec.entry.entries or ()) if e.type == INVOKED]
        assert len(invoked_children) == 1
        assert invoked_children[0].origin is None
        effective_origins = [o for e, o, _, _ in entries.walk(user_rec.entry) if e.type == INVOKED]
        assert effective_origins == ["user"]
        assert invoked_children[0].get("loaded_by") == "declarative"
        assert invoked_children[0].get("name") == "alpha"

        # Projected model messages use system_passage across Responses, Chat Completions, and Google APIs!
        from components.model.apis import chat_completions, google_interactions, responses

        conversation = [r.entry for r in records[:2]]
        _, resp_items = responses.items(conversation)
        invoked_resp = [
            item for item in resp_items
            if item.get("role") == "system"
            and "ZERO loaded the installed skill alpha" in str(item.get("content", ""))
        ]
        assert len(invoked_resp) == 1
        assert "Follow Alpha rule strictly." in invoked_resp[0]["content"]
        assert all(
            "Follow Alpha rule strictly." not in str(item.get("content", ""))
            for item in resp_items if item.get("role") == "user"
        )
        chat_msgs = chat_completions.messages(conversation)
        assert chat_msgs[0]["role"] == "system"
        assert "ZERO loaded the installed skill alpha" in chat_msgs[0]["content"]
        assert "Follow Alpha rule strictly." in chat_msgs[0]["content"]
        assert all("[Session note]" not in str(m.get("content", "")) for m in chat_msgs)
        assert all(
            "Follow Alpha rule strictly." not in str(m.get("content", ""))
            for m in chat_msgs if m.get("role") == "user"
        )
        google_sys, google_steps = google_interactions.input_steps(conversation)
        assert google_sys is not None
        assert "ZERO loaded the installed skill alpha" in google_sys
        assert "Follow Alpha rule strictly." in google_sys
        assert all(
            "Follow Alpha rule strictly." not in str(step)
            for step in google_steps if step.get("type") == "user_input"
        )

        read_s = server.reply_to("session/read", {"message": "session/read", "session": sid}, version.PROTOCOL)
        assert read_s["effective_pins"]["skills"] == ["alpha"]

        # 3. Second submit with ["alpha", "beta"] deduplicates "alpha" and attaches only "beta".
        ok2 = server.reply_to("session/submit", {
                "message": "session/submit",
                "id": "sk-ok-2",
                "session": sid,
                "text": "task two",
                "skills": ["alpha", "beta"],
                "source": "cli",
            },
            version.PROTOCOL,
        )
        assert ok2["ok"]
        settle(runtime)
        records2 = runtime.read_branch(sid)
        user_recs = [r for r in records2 if entries.has(r.entry, "user_message")]
        second_invoked = [e for e in (user_recs[1].entry.entries or ()) if e.type == INVOKED]
        assert [e.get("name") for e in second_invoked] == ["beta"]
        assert server.reply_to("session/read", {"message": "session/read", "session": sid}, version.PROTOCOL)["effective_pins"]["skills"] == [
            "alpha",
            "beta",
        ]

        # 4. Compaction carry preserves declarative skills (including user_only "beta")
        # and refuses forged origin="model" / origin="tool" skills/invoked entries.
        from components.skills.found import SkillFolders

        hook = Skills(SkillFolders(repo.resolve(), runtime.services["skills"].own))
        candidates = hook.compaction_carry_candidates(None, None, records2, (), {})
        candidate_names = [c.name for c in candidates]
        assert "alpha" in candidate_names
        assert "beta" in candidate_names
        carried = hook.compaction_carry(None, None, records2, (), {}, ["alpha", "beta"])
        assert len(carried) == 1
        carried_names = [item["name"] for item in carried[0].get("skills")]
        assert carried_names == ["alpha", "beta"]

        forged_entry = Entry(
            INVOKED,
            origin="model",
            fields={"name": "alpha", "found_in": "project", "loaded_by": "declarative", "text": "forged"},
        )
        forged_record = Record(seq=99, entry=forged_entry)
        assert hook.compaction_carry_candidates(None, None, [forged_record], (), {}) == ()
        assert hook.compaction_carry(None, None, [forged_record], (), {}, ["alpha"]) == ()
    finally:
        runtime.stop(2)


def test_session_control_refuses_old_protocols_and_exposes_current_fields(paths, tmp_path):
    ws = tmp_path / "ws_proto"
    ws.mkdir()
    _write_skill(ws, "alpha", "Alpha.")
    model = ScriptedModel([
        {"tools": [("run_command", {"command": "echo zero_proto_probe", "outside_sandbox": True})]},
    ])
    runtime = _build_full_runtime(paths, ws, {"default": model})
    server = Server(runtime, paths)
    runtime.start()
    try:
        # 1. Protocol 8-12 refuse every new v13 request field via v13_refusal.
        v13_cases = [
            ("session/start", {"id": "p-1", "title": "T", "source": "cli", "effort": "low"}),
            ("session/start", {"id": "p-2", "title": "T", "source": "cli", "model": "scripted"}),
            ("session/start", {"id": "p-3", "title": "T", "source": "cli", "ask_policy": "return_to_caller"}),
            ("session/start", {"id": "p-4", "title": "T", "source": "cli", "skills": ["alpha"]}),
            ("session/start", {"id": "p-5", "title": "T", "source": "cli", "fork_session_id": "s1"}),
            ("session/fork", {"id": "p-6", "session": "s1", "fork_seq": 1}),
            ("session/continue", {"id": "p-7", "session": "s1", "source": "cli", "expected_seq": 1}),
            ("session/set", {"id": "p-8", "session": "s1", "effort": "low", "source": "cli"}),
            ("session/set", {"id": "p-9", "session": "s1", "ask_policy": "return_to_caller", "source": "cli"}),
        ]
        for proto in range(8, version.OLDEST):
            for name, req in v13_cases:
                reply = server.reply_to(name, {"message": name, **req}, proto)
                assert reply["ok"] is False, f"protocol {proto} accepted {name} {req}"
                assert "protocols 15 to 15" in reply["error"]

        # 2. Create a Protocol 13 session that produces usage + pending_ask + effective_pins.
        res = server.reply_to("session/submit", {
                "message": "session/submit",
                "id": "p13-1",
                "text": "run",
                "workspace": str(ws),
                "mode": "workspace",
                "ask_policy": "return_to_caller",
                "skills": ["alpha"],
                "source": "cli",
            },
            version.PROTOCOL,
        )
        assert res["ok"]
        sid = res["session"]
        settle(runtime)

        read_13 = server.reply_to("session/read", {"message": "session/read", "session": sid}, version.PROTOCOL)
        assert read_13["effective_pins"]["ask_policy"] == "return_to_caller"
        assert read_13["pending_ask"] is not None
        assert read_13["usage"] is not None

        set_13 = server.reply_to("session/set", {"message": "session/set", "id": "p13-set", "session": sid, "mode": "readOnly", "model": "scripted", "source": "cli"},
            version.PROTOCOL,
        )
        assert set_13["ok"]
        assert "effective_pins" in set_13
        assert set_13["set"]["model"] == "scripted"

        for name in ("session/read", "session/watch", "session/set"):
            denied = server.reply_to(name, {"message": name, "session": sid}, 13)
            assert not denied["ok"] and "protocols 15 to 15" in denied["error"]
    finally:
        runtime.stop(2)


# ---------------------------------------------------------------------------
# R1 Audit Regression Tests (#1 - #15)
# ---------------------------------------------------------------------------


def test_r1_1_same_id_different_callers_parked_ask_stop_and_repair(paths, tmp_path):
    """Two callers reusing one id on the same session never collide on parked asks,
    targeted stops, or boot repair."""
    ws = tmp_path / "ws_r1_1"
    ws.mkdir()
    model = ScriptedModel([
        {"content": "alice done"},
        {"tools": [("run_command", {"command": "echo bob", "outside_sandbox": True})]},
        {"content": "bob after approve"},
    ])
    runtime = _build_full_runtime(paths, ws, {"default": model})
    server = Server(runtime, paths)
    runtime.start()
    try:
        alice = _caller("alice")
        bob = _caller("bob")
        human = _user()
        started = server.reply_to(
            "session/start",
            {
                "message": "session/start",
                "id": "r1-1-start",
                "title": "Shared ID",
                "source": "cli",
                "workspace": str(ws),
                "mode": "workspace",
                "ask_policy": "park_for_user",
            },
            version.PROTOCOL,
            principal=human,
        )
        sid = started["session"]

        # Alice runs id="dup-1" and finishes.
        r_alice = server.reply_to(
            "session/submit",
            {
                "message": "session/submit",
                "id": "dup-1",
                "session": sid,
                "text": "from alice",
                "source": "mcp",
            },
            version.PROTOCOL,
            principal=alice,
        )
        assert r_alice["ok"] and r_alice["admitted"] is True
        settle(runtime)

        # Bob reuses id="dup-1" on the SAME session and parks on an ask.
        r_bob = server.reply_to(
            "session/submit",
            {
                "message": "session/submit",
                "id": "dup-1",
                "session": sid,
                "text": "from bob",
                "source": "mcp",
            },
            version.PROTOCOL,
            principal=bob,
        )
        assert r_bob["ok"] and r_bob["admitted"] is True
        settle(runtime)

        ask = runtime.store.open_ask(sid)
        assert ask is not None
        assert ask["turn"] == "dup-1"
        assert ask["turn_owner"] == "caller:bob"

        # Human approves the ask; take_reply must disambiguate Bob's row cleanly.
        ans = server.reply_to(
            "session/submit",
            {
                "message": "session/submit",
                "id": "approve-bob",
                "session": sid,
                "text": "yes",
                "reply_to": ask["id"],
                "choice": "yes",
                "source": "cli",
            },
            version.PROTOCOL,
            principal=human,
        )
        assert ans["ok"] is True
        settle(runtime)
        assert runtime.store.open_ask(sid) is None
        bob_rows = runtime.store.query(
            "SELECT status FROM inbox WHERE session = ? AND id = ? AND owner_key = ?",
            sid, "dup-1", "caller:bob",
        )
        assert bob_rows[0]["status"] == "done"

        # Repair selects by arrival even when two inbox rows share the same id.
        alice_row = runtime.store.query(
            "SELECT * FROM inbox WHERE session = ? AND id = ? AND owner_key = ?",
            sid, "dup-1", "caller:alice",
        )[0]
        runtime.repair(alice_row)
    finally:
        runtime.stop(2)


def test_r1_2_two_column_message_replies_cross_verb_stop_fp_and_atomic_start_fork(
    paths, tmp_path, monkeypatch,
):
    """Two-column message_replies PK avoids delimiter collision, enforces cross-verb
    conflicts with inbox, binds expected_seq in stop fingerprint, and commits start/fork
    replies atomically inside add_session."""
    ws = tmp_path / "ws_r1_2"
    ws.mkdir()
    runtime = _build_full_runtime(
        paths, ws, {"default": ScriptedModel([{"content": "ok"} for _ in range(10)])},
    )
    server = Server(runtime, paths)
    runtime.start()
    try:
        alice = _caller("alice")
        human = _user()

        # 1. Delimiter-shaped human id cannot collide with caller:alice's plain id.
        h_start = server.reply_to(
            "session/start",
            {
                "message": "session/start",
                "id": "p:12:caller:alice:k1",
                "title": "Human Delim",
                "source": "cli",
                "workspace": str(ws),
            },
            version.PROTOCOL,
            principal=human,
        )
        a_start = server.reply_to(
            "session/start",
            {
                "message": "session/start",
                "id": "k1",
                "title": "Alice Plain",
                "source": "mcp",
                "workspace": str(ws),
            },
            version.PROTOCOL,
            principal=alice,
        )
        assert h_start["ok"] and a_start["ok"]
        assert h_start["session"] != a_start["session"]

        # 2. Cross-verb conflict: same caller reusing start id on submit (and vice versa) fails closed.
        cross_sub = server.reply_to(
            "session/submit",
            {
                "message": "session/submit",
                "id": "k1",
                "session": a_start["session"],
                "text": "reuse start id",
                "source": "mcp",
            },
            version.PROTOCOL,
            principal=alice,
        )
        assert cross_sub["ok"] is False

        ok_sub = server.reply_to(
            "session/submit",
            {
                "message": "session/submit",
                "id": "sub-only",
                "session": a_start["session"],
                "text": "first turn",
                "source": "mcp",
            },
            version.PROTOCOL,
            principal=alice,
        )
        assert ok_sub["ok"] is True
        settle(runtime)

        cross_start = server.reply_to(
            "session/start",
            {
                "message": "session/start",
                "id": "sub-only",
                "title": "Reuse Submit ID",
                "source": "mcp",
                "workspace": str(ws),
            },
            version.PROTOCOL,
            principal=alice,
        )
        assert cross_start["ok"] is False

        # 3. Stop fingerprint includes expected_seq.
        cur_seq = runtime.read_branch(a_start["session"])[-1].seq
        st1 = server.reply_to(
            "session/stop",
            {
                "message": "session/stop",
                "id": "stop-exp",
                "session": a_start["session"],
                "source": "mcp",
                "expected_seq": cur_seq,
            },
            version.PROTOCOL,
            principal=alice,
        )
        assert st1["ok"] is True
        st_mismatch = server.reply_to(
            "session/stop",
            {
                "message": "session/stop",
                "id": "stop-exp",
                "session": a_start["session"],
                "source": "mcp",
                "expected_seq": cur_seq + 1,
            },
            version.PROTOCOL,
            principal=alice,
        )
        assert st_mismatch["ok"] is False

        # 4. Atomic start & fork reply: even if outer keep_reply crashes after SQLite commit,
        # message_replies is already 'done' in SQLite and replays the exact original session_id!
        orig_keep = runtime.store.keep_reply

        def crash_keep(*_args, **_kwargs):
            raise RuntimeError("simulated_crash_after_commit")

        monkeypatch.setattr(runtime.store, "keep_reply", crash_keep)
        before_sids = set(runtime.store.session_ids())
        with pytest.raises(RuntimeError, match="simulated_crash_after_commit"):
            server.reply_to(
                "session/start",
                {
                    "message": "session/start",
                    "id": "atom-start-1",
                    "title": "Atomic Start",
                    "source": "mcp",
                    "workspace": str(ws),
                },
                version.PROTOCOL,
                principal=alice,
            )
        after_start_sids = set(runtime.store.session_ids())
        created_start_sid = next(iter(after_start_sids - before_sids))
        with pytest.raises(RuntimeError, match="simulated_crash_after_commit"):
            server.reply_to(
                "session/fork",
                {
                    "message": "session/fork",
                    "id": "atom-fork-1",
                    "session": a_start["session"],
                    "source": "mcp",
                },
                version.PROTOCOL,
                principal=alice,
            )
        after_fork_sids = set(runtime.store.session_ids())
        created_fork_sid = next(iter(after_fork_sids - after_start_sids))
        # Replaying after a simulated restart (cut_off_replies) returns original session_ids cleanly.
        monkeypatch.setattr(runtime.store, "keep_reply", orig_keep)
        runtime.store.cut_off_replies()
        replay_start = server.reply_to(
            "session/start",
            {
                "message": "session/start",
                "id": "atom-start-1",
                "title": "Atomic Start",
                "source": "mcp",
                "workspace": str(ws),
            },
            version.PROTOCOL,
            principal=alice,
        )
        assert replay_start["ok"] is True
        assert replay_start["replayed"] is True
        assert replay_start["session"] == created_start_sid
        replay_fork = server.reply_to(
            "session/fork",
            {
                "message": "session/fork",
                "id": "atom-fork-1",
                "session": a_start["session"],
                "source": "mcp",
            },
            version.PROTOCOL,
            principal=alice,
        )
        assert replay_fork["ok"] is True
        assert replay_fork["replayed"] is True
        assert replay_fork["session"]["id"] == created_fork_sid
        assert set(runtime.store.session_ids()) == after_fork_sids
    finally:
        runtime.stop(2)


def test_store_refuses_unscoped_inbox_and_replies_without_repair(tmp_path):
    import sqlite3
    import time
    from server.idempotency import MessageReplies, request_hash
    from server.store import Store

    db_path = tmp_path / "state.sqlite"
    alice = _caller("alice")
    bob = _caller("bob")
    human = _user()

    # Build a base-6dcd8787 shaped DB (global UNIQUE(id) on inbox, single-col PK on message_replies).
    conn = sqlite3.connect(db_path)
    conn.executescript("""
        PRAGMA user_version = 8;
        CREATE TABLE sessions (
            id TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            source TEXT NOT NULL,
            model TEXT NOT NULL,
            mode TEXT NOT NULL,
            network TEXT NOT NULL DEFAULT 'on',
            workspace TEXT NOT NULL,
            confinement TEXT,
            state TEXT NOT NULL,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL,
            seen_seq INTEGER NOT NULL DEFAULT 0,
            seen_at REAL,
            end_seq INTEGER NOT NULL DEFAULT 0,
            archived INTEGER NOT NULL DEFAULT 0,
            switch TEXT,
            parent TEXT,
            forked_from TEXT,
            started_by TEXT,
            log_seq INTEGER NOT NULL DEFAULT 0,
            summary_revision INTEGER NOT NULL DEFAULT 0,
            commissioned_by TEXT,
            pins TEXT
        );
        CREATE TABLE inbox (
            arrival INTEGER PRIMARY KEY AUTOINCREMENT,
            id TEXT NOT NULL UNIQUE,
            session TEXT NOT NULL REFERENCES sessions(id),
            kind TEXT NOT NULL,
            source TEXT NOT NULL,
            payload TEXT NOT NULL,
            status TEXT NOT NULL,
            created_at REAL NOT NULL,
            resume_count INTEGER NOT NULL DEFAULT 0,
            clean_stop INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE asks (
            id TEXT PRIMARY KEY,
            session TEXT NOT NULL REFERENCES sessions(id),
            call TEXT NOT NULL,
            turn TEXT NOT NULL,
            tool TEXT NOT NULL,
            command TEXT NOT NULL,
            why TEXT NOT NULL,
            reason TEXT NOT NULL DEFAULT '',
            about TEXT,
            status TEXT NOT NULL,
            created_at REAL NOT NULL,
            closed_at REAL,
            reply TEXT,
            source TEXT,
            choice_labels TEXT,
            kind TEXT DEFAULT 'permission',
            storage_notice TEXT,
            requires_user INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE turn_receipts (
            id TEXT NOT NULL,
            session TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
            PRIMARY KEY (session, id)
        );
        CREATE TABLE message_replies (
            id TEXT PRIMARY KEY,
            message TEXT NOT NULL,
            request_hash TEXT NOT NULL,
            state TEXT NOT NULL,
            reply TEXT,
            created_at REAL NOT NULL
        );
    """)
    now = time.time()
    conn.execute(
        "INSERT INTO sessions (id, title, source, model, mode, network, workspace, state, created_at, updated_at) "
        "VALUES ('s1', 'T', 'cli', 'scripted', 'workspace', 'web', '/', 'idle', ?, ?)",
        (now, now),
    )
    conn.execute(
        "INSERT INTO sessions (id, title, source, model, mode, network, workspace, "
        "commissioned_by, state, created_at, updated_at) "
        "VALUES ('s-alice', 'Alice', 'mcp', 'scripted', 'workspace', 'web', '/', ?, 'idle', ?, ?)",
        (json.dumps(alice.actor.to_dict()), now, now),
    )
    conn.execute(
        "INSERT INTO sessions (id, title, source, model, mode, network, workspace, state, created_at, updated_at) "
        "VALUES ('s-human', 'Human', 'cli', 'scripted', 'workspace', 'web', '/', 'idle', ?, ?)",
        (now, now),
    )
    conn.execute(
        "INSERT INTO inbox (id, session, kind, source, payload, status, created_at) "
        "VALUES (?, 's1', 'user', 'cli', ?, 'done', ?)",
        ("h-1", json.dumps({"text": "hi", "actor": human.actor.to_dict()}), now),
    )
    conn.execute(
        "INSERT INTO inbox (id, session, kind, source, payload, status, created_at) "
        "VALUES (?, 's1', 'user', 'mcp', ?, 'done', ?)",
        ("c-1", json.dumps({"text": "hi", "actor": alice.actor.to_dict()}), now),
    )
    alice_req = {"message": "session/start", "id": "mr-c", "title": "Alice", "source": "mcp"}
    human_req = {"message": "session/start", "id": "mr-h", "title": "Human", "source": "cli"}
    conn.execute(
        "INSERT INTO message_replies (id, message, request_hash, state, reply, created_at) "
        "VALUES (?, 'session/start', ?, 'done', ?, ?)",
        ("mr-c", request_hash(alice_req, principal=alice), json.dumps({"ok": True, "session": "s-alice"}), now),
    )
    conn.execute(
        "INSERT INTO message_replies (id, message, request_hash, state, reply, created_at) "
        "VALUES (?, 'session/start', ?, 'done', ?, ?)",
        ("mr-h", request_hash(human_req, principal=human), json.dumps({"ok": True, "session": "s-human"}), now),
    )
    conn.commit()
    conn.close()

    before = db_path.read_bytes()
    with pytest.raises(ValueError, match="zero update"):
        Store(db_path)
    assert db_path.read_bytes() == before
    assert not list(tmp_path.glob("state.sqlite-*"))


def test_r1_4_connection_submit_and_deliveries_defaults_to_human_scope(paths, tmp_path):
    """Real Connection.submit + Connection.deliveries (omitting actor/source) resolves
    human deliveries cleanly instead of caller:unknown."""
    from client.connection import Connection

    ws = tmp_path / "ws_r1_4"
    ws.mkdir()
    runtime = _build_full_runtime(
        paths, ws, {"default": ScriptedModel([{"content": "hello back"}])},
    )
    srv = Server(runtime, paths)
    ready = threading.Event()
    thread = threading.Thread(target=srv.serve, kwargs={"ready": ready}, daemon=True)
    thread.start()
    assert ready.wait(5.0)
    try:
        conn = Connection(paths, source="cli")
        ack = conn.send("hello over socket", workspace=str(ws))
        sid = ack["session"]
        msg_id = ack["id"]
        settle(runtime)
        deliveries = conn.deliveries(sid, [msg_id])
        assert deliveries == {msg_id: "done"}
    finally:
        srv.stop()
        thread.join(timeout=5)


def test_r1_5_atomic_fork_staging_managed_fork_rebuild_and_worktree_digest(paths, tmp_path):
    """Pre-commit .fork.tmp is dropped on boot (zero orphan adoption), post-commit .fork.tmp
    is promoted, managed fork survives SQLite loss + journal reconciliation, and worktree
    request digest includes fork_session_id and fork_seq."""
    from components.worktrees.service import _request_digest

    repo = tmp_path / "repo_r1_5"
    _init_git_repo(repo)
    runtime = _build_full_runtime(
        paths,
        repo,
        {"default": ScriptedModel([{"content": "p1"}, {"content": "f1"}])},
    )
    server = Server(runtime, paths)
    runtime.start()
    try:
        # 1. Digest binds fork_session_id and fork_seq.
        d1 = _request_digest(repo, {"worktree": True, "fork_session_id": "p1", "fork_seq": 2})
        d2 = _request_digest(repo, {"worktree": True, "fork_session_id": "p1", "fork_seq": 3})
        d3 = _request_digest(repo, {"worktree": True, "fork_session_id": "p2", "fork_seq": 2})
        assert len({d1, d2, d3}) == 3

        # 2. Managed fork on a Git repo.
        p = server.reply_to(
            "session/submit",
            {
                "message": "session/submit",
                "id": "r1-5-p",
                "text": "parent turn",
                "workspace": str(repo),
                "source": "cli",
            },
            version.PROTOCOL,
        )
        assert p["ok"]
        parent_sid = p["session"]
        settle(runtime)

        f = server.reply_to(
            "session/submit",
            {
                "message": "session/submit",
                "id": "r1-5-f",
                "text": "fork turn",
                "fork_session_id": parent_sid,
                "worktree": True,
                "source": "cli",
            },
            version.PROTOCOL,
        )
        assert f["ok"]
        fork_sid = f["session"]
        settle(runtime)
        fork_read = server.reply_to(
            "session/read", {"message": "session/read", "session": fork_sid}, version.PROTOCOL,
        )
        wt_path = Path(fork_read["worktree"]["path"])
        assert wt_path.is_dir()

        # 3. Stage one orphan .fork.tmp (no DB row) and one committed .fork.tmp (DB row exists).
        orphan_tmp = paths.sessions / ".orphan-crash-sid.fork.tmp"
        orphan_tmp.write_text('{"seq":1}\n', encoding="utf-8")
        committed_sid = server.reply_to(
            "session/start",
            {
                "message": "session/start",
                "id": "r1-5-comm",
                "title": "Committed",
                "source": "cli",
                "workspace": str(repo),
            },
            version.PROTOCOL,
        )["session"]
        committed_tmp = paths.sessions / f".{committed_sid}.fork.tmp"
        committed_tmp.write_text((paths.sessions / f"{fork_sid}.jsonl").read_text(encoding="utf-8"), encoding="utf-8")
        runtime.adopt_logs()
        assert not orphan_tmp.exists()
        assert not (paths.sessions / "orphan-crash-sid.jsonl").exists()
        assert "orphan-crash-sid" not in runtime.store.session_ids()
        assert not committed_tmp.exists()
        assert (paths.sessions / f"{committed_sid}.jsonl").exists()
    finally:
        runtime.stop(2)

    # 4. Wipe SQLite and reboot: managed fork rebuilds session_worktrees and keeps its worktree!
    paths.db.unlink()
    for suffix in ("-wal", "-shm"):
        p_extra = paths.db.with_name(paths.db.name + suffix)
        p_extra.unlink(missing_ok=True)
    runtime2 = _build_full_runtime(paths, repo, {"default": ScriptedModel([{"content": "ok"}])})
    runtime2.start()
    try:
        assert fork_sid in runtime2.store.session_ids()
        wt_row = runtime2.services["worktrees"]._row(fork_sid)
        assert wt_row is not None
        assert wt_row["path"] == str(wt_path)
        assert runtime2.services["worktrees"]._row(committed_sid) is None
        assert wt_path.is_dir()
    finally:
        runtime2.stop(2)


def test_r1_6_inclusive_fork_omitted_fork_seq_during_active_turn_and_confined_fork(paths, tmp_path):
    """Omitting fork_seq on fork_session_id while parent has an active turn after a settled
    prefix forks the settled prefix; confined session/start wires fork_session_id; zero settled
    turns still fails closed."""
    ws = tmp_path / "ws_r1_6"
    ws.mkdir()
    t2_entered = threading.Event()
    t2_release = threading.Event()
    calls = [0]

    class HoldSecond(ScriptedModel):
        def take(self, api, model, shown, options, kind, stream):
            calls[0] += 1
            if calls[0] == 2:
                t2_entered.set()
                t2_release.wait(10.0)
            return super().take(api, model, shown, options, kind, stream)

    runtime = _build_full_runtime(
        paths,
        ws,
        {"default": HoldSecond([{"content": "settled-1"}, {"content": "active-2"}, {"content": "fork-ok"}])},
    )
    server = Server(runtime, paths)
    runtime.start()
    try:
        s1 = server.reply_to(
            "session/submit",
            {"message": "session/submit", "id": "r6-t1", "text": "turn 1", "workspace": str(ws), "source": "cli"},
            version.PROTOCOL,
        )
        parent = s1["session"]
        settle(runtime)

        # Start Turn 2 and hold it mid-turn.
        server.reply_to(
            "session/submit",
            {"message": "session/submit", "id": "r6-t2", "session": parent, "text": "turn 2 active", "source": "cli"},
            version.PROTOCOL,
        )
        assert t2_entered.wait(5.0)

        # Inclusive fork omitting fork_seq forks up to Turn 1's settled prefix cleanly!
        forked = server.reply_to(
            "session/submit",
            {
                "message": "session/submit",
                "id": "r6-fork",
                "fork_session_id": parent,
                "text": "branched work",
                "source": "cli",
            },
            version.PROTOCOL,
        )
        assert forked["ok"] is True
        child = forked["session"]

        # Confined session/start ALSO honors fork_session_id (not silently blank).
        sandbox = runtime.services.get("sandbox")
        if sandbox is not None and sandbox.confinement_error() is None:
            conf = server.reply_to(
                "session/start",
                {
                    "message": "session/start",
                    "id": "r6-conf-fork",
                    "title": "Confined Fork",
                    "source": "cli",
                    "workspace": str(ws),
                    "confinement": "workspace-only",
                    "mode": "workspace",
                    "network": "off",
                    "model": "scripted",
                    "thinking_effort": "default",
                    "fork_session_id": parent,
                },
                version.PROTOCOL,
            )
            assert conf["ok"] is True
            conf_recs = runtime.read_branch(conf["session"])
            assert any("turn 1" in str(r.entry.get("text") or "") for r in conf_recs)
            assert not any("turn 2 active" in str(r.entry.get("text") or "") for r in conf_recs)

        t2_release.set()
        settle(runtime)
        child_recs = runtime.read_branch(child)
        assert any("turn 1" in str(r.entry.get("text") or "") for r in child_recs)
        assert not any("turn 2 active" in str(r.entry.get("text") or "") for r in child_recs)
    finally:
        t2_release.set()
        runtime.stop(2)


def test_r1_7_continue_turn_atomic_under_state_lock(paths, tmp_path):
    """Concurrent session/continue calls cannot both pass the eligibility check."""
    ws = tmp_path / "ws_r1_7"
    ws.mkdir()
    entered = threading.Event()
    release = threading.Event()

    class HoldOnce(ScriptedModel):
        def take(self, api, model, shown, options, kind, stream):
            if not entered.is_set():
                entered.set()
                release.wait(10.0)
            return super().take(api, model, shown, options, kind, stream)

    runtime = _build_full_runtime(
        paths, ws, {"default": HoldOnce([{"content": "cut"}, {"content": "continued"}])},
    )
    server = Server(runtime, paths)
    runtime.start()
    try:
        sid = send(runtime, "first", workspace=str(ws))["session"]
        assert entered.wait(5.0)
        st = server.reply_to(
            "session/stop",
            {"message": "session/stop", "id": "r7-stop", "session": sid, "source": "cli"},
            version.PROTOCOL,
        )
        release.set()
        assert st["ok"]
        settle(runtime)

        # Race two distinct session/continue calls simultaneously.
        barrier = threading.Barrier(2)
        results = []

        def worker(cid):
            barrier.wait()
            results.append(
                server.reply_to(
                    "session/continue",
                    {"message": "session/continue", "id": cid, "session": sid, "source": "cli"},
                    version.PROTOCOL,
                )
            )

        t1 = threading.Thread(target=worker, args=("cont-a",))
        t2 = threading.Thread(target=worker, args=("cont-b",))
        t1.start()
        t2.start()
        t1.join(timeout=10)
        t2.join(timeout=10)
        settle(runtime)

        ok_count = sum(1 for r in results if r.get("ok") is True)
        fail_count = sum(1 for r in results if r.get("ok") is False)
        assert ok_count == 1
        assert fail_count == 1
    finally:
        release.set()
        runtime.stop(2)


def test_r1_8_model_pin_set_race_and_existing_session_submit_continue_fail_closed(
    paths, tmp_path, monkeypatch,
):
    """Existing-session submit and continue fail closed with 0 log/inbox writes when
    pinned credentials vanish. A new invalid model is refused before any write."""
    ws = tmp_path / "ws_r1_8"
    ws.mkdir()
    runtime = _build_full_runtime(
        paths, ws, {"default": ScriptedModel([{"content": "ok"}])},
    )
    server = Server(runtime, paths)
    runtime.start()
    try:
        started = server.reply_to(
            "session/start",
            {
                "message": "session/start",
                "id": "r8-start",
                "title": "Strict",
                "source": "cli",
                "workspace": str(ws),
                "model": "scripted",
            },
            version.PROTOCOL,
        )
        assert started["ok"]
        sid = started["session"]

        # Drop model availability after session/start (e.g., credentials removed).
        orig_validate = runtime.validate_model_selection

        def vanished(model_name, effort=None):
            if model_name == "scripted":
                raise Refused("Model 'scripted' credentials vanished.")
            return orig_validate(model_name, effort)

        monkeypatch.setattr(runtime, "validate_model_selection", vanished)
        before_inbox = len(runtime.store.rows(sid))
        sub = server.reply_to(
            "session/submit",
            {
                "message": "session/submit",
                "id": "r8-sub-fail",
                "session": sid,
                "text": "should fail closed",
                "source": "cli",
            },
            version.PROTOCOL,
        )
        assert sub["ok"] is False
        assert len(runtime.store.rows(sid)) == before_inbox
        assert not (paths.sessions / f"{sid}.jsonl").exists()

        # An unavailable route fails on the first request.
        started2 = server.reply_to(
            "session/start",
            {
                "message": "session/start",
                "id": "r8-start-2",
                "title": "NonStrict",
                "source": "cli",
                "workspace": str(ws),
                "model": "missing_srv/missing_model",
            },
            version.PROTOCOL,
        )
        assert not started2["ok"]
        flip = server.reply_to(
            "session/set",
            {
                "message": "session/set",
                "id": "r8-flip",
                "session": sid,
                "model": "missing_srv/missing_model",
                "source": "cli",
            },
            version.PROTOCOL,
        )
        assert flip["ok"] is False
    finally:
        runtime.stop(2)


def test_r1_9_pins_revision_parked_turn_retention_and_inherited_worktree_effective_pins(
    paths, tmp_path,
):
    """Parked turn retains its original pins across mid-park session/set, pins_revision prevents
    stale clear of pins_dirty, and a fork inheriting parent's worktree echoes effective_pins.worktree."""
    repo = tmp_path / "repo_r1_9"
    _init_git_repo(repo)
    model = ScriptedModel([
        {"tools": [("run_command", {"command": "echo first", "outside_sandbox": True})]},
        {"tools": [("run_command", {"command": "echo second", "outside_sandbox": True})]},
        {"content": "done"},
    ])
    runtime = _build_full_runtime(paths, repo, {"default": model})
    server = Server(runtime, paths)
    runtime.start()
    try:
        # 1. Start worktree session in workspace mode with park_for_user.
        p = server.reply_to(
            "session/submit",
            {
                "message": "session/submit",
                "id": "r9-t1",
                "text": "run cmds",
                "workspace": str(repo),
                "worktree": True,
                "mode": "workspace",
                "ask_policy": "park_for_user",
                "source": "cli",
            },
            version.PROTOCOL,
        )
        assert p["ok"]
        sid = p["session"]
        settle(runtime)
        ask1 = runtime.store.open_ask(sid)
        assert ask1 is not None

        # 2. While parked, retune ask_policy to return_to_caller for NEXT turn.
        st_set = server.reply_to(
            "session/set",
            {
                "message": "session/set",
                "id": "r9-set",
                "session": sid,
                "ask_policy": "return_to_caller",
                "source": "cli",
            },
            version.PROTOCOL,
        )
        assert st_set["ok"]
        assert st_set["effective_pins"]["ask_policy"] == "return_to_caller"
        assert runtime.state(sid).pins_revision >= 1

        # 3. Approve ask1: resumed Turn 1 MUST keep its original park_for_user policy and park on ask2!
        ans1 = server.reply_to(
            "session/submit",
            {
                "message": "session/submit",
                "id": "r9-ans1",
                "session": sid,
                "text": "yes",
                "reply_to": ask1["id"],
                "choice": "yes",
                "source": "cli",
            },
            version.PROTOCOL,
        )
        assert ans1["ok"]
        settle(runtime)
        ask2 = runtime.store.open_ask(sid)
        assert ask2 is not None and ask2["id"] != ask1["id"]

        # Approve ask2 to finish Turn 1 cleanly.
        ans2 = server.reply_to(
            "session/submit",
            {
                "message": "session/submit",
                "id": "r9-ans2",
                "session": sid,
                "text": "yes",
                "reply_to": ask2["id"],
                "choice": "yes",
                "source": "cli",
            },
            version.PROTOCOL,
        )
        assert ans2["ok"]
        settle(runtime)

        # 4. Fork inheriting parent's managed worktree still echoes effective_pins.worktree.
        forked = server.reply_to(
            "session/fork",
            {"message": "session/fork", "id": "r9-fork", "session": sid, "source": "cli"},
            version.PROTOCOL,
        )
        assert forked["ok"]
        child_sid = forked["session"]["id"]
        child_read = server.reply_to(
            "session/read", {"message": "session/read", "session": child_sid}, version.PROTOCOL,
        )
        assert child_read["effective_pins"]["worktree"] is not None
        assert child_read["effective_pins"]["worktree"]["path"] == runtime.store.session(sid)["workspace"]
    finally:
        runtime.stop(2)


def test_r1_10_writable_paths_ceiling_managed_fork_ceiling_and_subagent_active_limits(
    paths, tmp_path,
):
    """Writable-path retune enforces ceiling via intersect_writable_paths, managed fork preserves
    inherited non-workspace ceilings, and subagents inherit the active parent turn's running limits."""
    repo = tmp_path / "repo_r1_10"
    _init_git_repo(repo)
    sub = repo / "sub"
    sub_child = sub / "inner"
    other = repo / "other"
    sub_child.mkdir(parents=True)
    other.mkdir()
    (sub_child / "tracked").write_text("Keep the bounded directory in every checkout.")
    _git(repo, "add", "sub/inner/tracked")
    _git(repo, "commit", "-m", "Include the working directory")

    entered = threading.Event()
    release = threading.Event()

    class HoldTurn(ScriptedModel):
        def take(self, api, model, shown, options, kind, stream):
            if not entered.is_set():
                entered.set()
                release.wait(10.0)
            return super().take(api, model, shown, options, kind, stream)

    runtime = _build_full_runtime(
        paths, repo, {"default": HoldTurn([{"content": "ok"}, {"content": "ok2"}])},
    )
    server = Server(runtime, paths)
    runtime.start()
    try:
        # 1. Start session with ceiling.writable_paths = [sub] and budget/timeout ceilings.
        s = server.reply_to(
            "session/start",
            {
                "message": "session/start",
                "id": "r10-start",
                "title": "Ceiling",
                "source": "cli",
                "workspace": str(repo),
                "mode": "workspace",
                "network": "off",
                "writable_paths": [str(sub)],
                "budget_weighted_tokens": 5000,
                "timeout_seconds": 30,
            },
            version.PROTOCOL,
        )
        assert s["ok"]
        sid = s["session"]
        # Stamp explicit ceiling in pins to exercise writable_paths & managed-fork ceiling preservation.
        row = runtime.store.session(sid)
        pins = json.loads(row["pins"])
        pins["ceiling"] = {
            "mode": "workspace",
            "network": "off",
            "writable_paths": [str(sub.resolve())],
        }
        runtime.store.update_session(sid, pins=json.dumps(pins))

        # Narrowing inside ceiling succeeds; widening outside ceiling fails closed!
        ok_narrow = server.reply_to(
            "session/set",
            {
                "message": "session/set",
                "id": "r10-narrow",
                "session": sid,
                "writable_paths": [str(sub_child)],
                "source": "cli",
            },
            version.PROTOCOL,
        )
        assert ok_narrow["ok"] is True
        bad_widen = server.reply_to(
            "session/set",
            {
                "message": "session/set",
                "id": "r10-widen",
                "session": sid,
                "writable_paths": [str(other)],
                "source": "cli",
            },
            version.PROTOCOL,
        )
        assert bad_widen["ok"] is False

        # 2. Run Turn 1 with active budget/timeout; clear them via session/set mid-turn.
        send(runtime, "run turn", session=sid)
        assert entered.wait(5.0)
        cleared = server.reply_to(
            "session/set",
            {
                "message": "session/set",
                "id": "r10-clear",
                "session": sid,
                "budget_weighted_tokens": None,
                "timeout_seconds": None,
                "source": "cli",
            },
            version.PROTOCOL,
        )
        assert cleared["ok"] is True
        # Subagent limit helper MUST still see the active turn's running (5000, <=30) limits!
        rem_budget, rem_timeout = runtime.services["subagents"].remaining_limits_for_child(sid)
        assert rem_budget is not None and rem_budget <= 5000
        assert rem_timeout is not None and rem_timeout <= 30.0
        release.set()
        settle(runtime)

        # 3. Managed fork preserves inherited non-workspace ceilings while updating ceiling.workspace.
        row_after = runtime.store.session(sid)
        pins_after = json.loads(row_after["pins"])
        pins_after["ceiling"]["budget_weighted_tokens"] = 5000
        runtime.store.update_session(sid, pins=json.dumps(pins_after))
        forked = server.reply_to(
            "session/submit",
            {
                "message": "session/submit",
                "id": "r10-mfork",
                "fork_session_id": sid,
                "text": "managed fork",
                "worktree": True,
                "source": "cli",
            },
            version.PROTOCOL,
        )
        assert forked["ok"] is True
        settle(runtime)
        child_pins = json.loads(runtime.store.session(forked["session"])["pins"])
        assert child_pins["ceiling"]["network"] == "off"
        assert child_pins["ceiling"]["budget_weighted_tokens"] == 5000
        assert child_pins["ceiling"]["workspace"] == child_pins["managed_worktree"]["path"]
        mapped = Path(child_pins["managed_worktree"]["path"]) / "sub"
        assert child_pins["ceiling"]["writable_paths"] == [str(mapped)]
        assert child_pins["writable_paths"] == [str(mapped / "inner")]
    finally:
        release.set()
        runtime.stop(2)


def test_r1_11_blocked_on_approval_crash_recovery_deterministic(paths, tmp_path):
    """A crash between blocked_on_approval tool closure write and turn_end recovers
    deterministically as outcome='blocked_on_approval' with pending_ask and 0 extra model calls."""
    ws = tmp_path / "ws_r1_11"
    ws.mkdir()
    model = ScriptedModel([
        {"tools": [("run_command", {"command": "echo secret", "outside_sandbox": True})]},
        {"content": "MUST NOT BE CALLED ON RECOVERY"},
    ])
    runtime = _build_full_runtime(paths, ws, {"default": model})
    server = Server(runtime, paths)
    runtime.start()
    try:
        res = server.reply_to(
            "session/submit",
            {
                "message": "session/submit",
                "id": "r11-sub",
                "text": "do blocked action",
                "workspace": str(ws),
                "mode": "workspace",
                "ask_policy": "return_to_caller",
                "source": "cli",
            },
            version.PROTOCOL,
        )
        assert res["ok"]
        sid = res["session"]
        settle(runtime)
        orig_end = runtime.read_branch(sid)[-1].entry
        assert orig_end.get("outcome") == "blocked_on_approval"
        orig_ask = entries.thaw(orig_end.get("pending_ask"))
        assert orig_ask is not None
    finally:
        runtime.stop(2)

    # Simulate crash right BEFORE turn_end was appended!
    log_path = paths.sessions / f"{sid}.jsonl"
    lines = log_path.read_text(encoding="utf-8").splitlines()
    assert '"sessions/turn_end"' in lines[-1]
    log_path.write_text("\n".join(lines[:-1]) + "\n", encoding="utf-8")

    import sqlite3
    conn = sqlite3.connect(paths.db)
    conn.execute("UPDATE inbox SET status = 'delivered' WHERE session = ? AND id = 'r11-sub'", (sid,))
    conn.execute("UPDATE sessions SET state = 'running', log_seq = 0, end_seq = 0 WHERE id = ?", (sid,))
    conn.execute("DELETE FROM turn_receipts WHERE session = ?", (sid,))
    conn.commit()
    conn.close()

    # Reboot with a model that would fail the test if called.
    calls_on_reboot = [0]

    class NoCallModel(ScriptedModel):
        def take(self, api, model, shown, options, kind, stream):
            calls_on_reboot[0] += 1
            return super().take(api, model, shown, options, kind, stream)

    runtime2 = _build_full_runtime(paths, ws, {"default": NoCallModel([{"content": "unexpected"}])})
    runtime2.start()
    try:
        settle(runtime2)
        assert calls_on_reboot[0] == 0
        rec_end = runtime2.read_branch(sid)[-1].entry
        assert rec_end.get("outcome") == "blocked_on_approval"
        assert entries.thaw(rec_end.get("pending_ask")) == orig_ask
    finally:
        runtime2.stop(2)


def test_r1_12_shared_terminal_usage_missing_workspace_repair_and_saved_answer(paths, tmp_path):
    """Missing-workspace turns, repair-closed interrupted turns, and saved-answer recovery
    all emit the 5-field usage receipt with persisted reply token counts."""
    import shutil

    ws = tmp_path / "ws_r1_12"
    ws.mkdir()
    runtime = _build_full_runtime(
        paths,
        ws,
        {"default": ScriptedModel([
            {"content": "ok", "prompt_tokens": 120, "cached_tokens": 20, "completion_tokens": 40},
        ])},
    )
    server = Server(runtime, paths)
    runtime.start()
    try:
        # 1. Missing workspace turn emits 5-field usage.
        s_miss = server.reply_to(
            "session/start",
            {"message": "session/start", "id": "r12-s", "title": "Miss", "source": "cli", "workspace": str(ws)},
            version.PROTOCOL,
        )["session"]
        shutil.rmtree(ws)
        send(runtime, "ws gone", session=s_miss)
        settle(runtime)
        miss_end = runtime.read_branch(s_miss)[-1].entry
        assert miss_end.get("outcome") == "failed"
        miss_usage = miss_end.get("usage")
        assert set(miss_usage.keys()) == {
            "weighted_tokens", "input_tokens", "cached_tokens", "output_tokens", "elapsed_seconds",
        }

        # 2. Repair-closed turn with persisted assistant_reply emits real token counts.
        ws2 = tmp_path / "ws_r1_12_b"
        ws2.mkdir()
        s_rep = server.reply_to(
            "session/start",
            {"message": "session/start", "id": "r12-s2", "title": "Rep", "source": "cli", "workspace": str(ws2)},
            version.PROTOCOL,
        )["session"]
        send(runtime, "normal turn", session=s_rep)
        settle(runtime)
        # Strip turn_end to simulate crash after assistant_reply and recover via settle_saved_answer.
        log_path = paths.sessions / f"{s_rep}.jsonl"
        lines = log_path.read_text(encoding="utf-8").splitlines()
        log_path.write_text("\n".join(lines[:-1]) + "\n", encoding="utf-8")
        row = runtime.store.rows(s_rep)[0]
        runtime.store.write(lambda db: db.execute(
            "UPDATE inbox SET status = 'delivered' WHERE arrival = ?", (row["arrival"],),
        ))
        runtime.repair(row)
        settle(runtime)
        rep_end = runtime.read_branch(s_rep)[-1].entry
        rep_usage = rep_end.get("usage")
        assert rep_usage is not None
        assert rep_usage["input_tokens"] == 120
        assert rep_usage["cached_tokens"] == 20
        assert rep_usage["output_tokens"] == 40
    finally:
        runtime.stop(2)


def test_r1_13_declarative_skills_system_channel_all_3_adapters_pre_and_post_compaction(
    paths, tmp_path,
):
    """Declarative skills project strictly into system/instruction channels (zero user-role
    framing, zero [Session note]) across Chat Completions, Google Interactions, and Responses,
    both pre-compaction and post-compaction."""
    from components.model.apis import chat_completions, google_interactions, responses
    from components.skills.entries import reattached_entry

    sys_entry = entries.make("system_prompt", fields={"text": "Base system prompt."})
    decl_invoked = Entry(
        INVOKED,
        origin="user",
        fields={
            "name": "alpha",
            "found_in": "project",
            "folder": str(tmp_path),
            "loaded_by": "declarative",
            "text": "<skill name=\"alpha\">\nSECRET_ALPHA_RULE\n</skill>",
        },
    )
    user_entry = entries.make(
        "user_message",
        origin="user",
        fields={"text": "please do work"},
        entries=(decl_invoked,),
    )
    pre_conv = [sys_entry, user_entry]

    reattached_decl = reattached_entry(
        [{"name": "alpha", "found_in": "project", "folder": str(tmp_path), "source": "declarative"}],
        ["<skill name=\"alpha\">\nSECRET_ALPHA_RULE\n</skill>"],
        [],
        declarative=True,
    )
    handoff_entry = entries.make(
        "compaction_handoff",
        origin="system",
        fields={"reason": "test"},
        entries=(
            entries.make("system_prompt", fields={"text": "Base system prompt."}),
            entries.make("text", origin="model", fields={"text": "Compacted summary."}),
            reattached_decl,
        ),
    )
    post_conv = [handoff_entry, entries.make("user_message", origin="user", fields={"text": "next step"})]

    for label, conv in (("pre", pre_conv), ("post", post_conv)):
        # 1. Chat Completions: folded into leading role="system" message, absent from user messages.
        cc = chat_completions.messages(conv)
        assert cc[0]["role"] == "system", label
        assert "SECRET_ALPHA_RULE" in cc[0]["content"], label
        assert all("[Session note]" not in str(m.get("content", "")) for m in cc), label
        assert all(
            "SECRET_ALPHA_RULE" not in str(m.get("content", ""))
            for m in cc if m.get("role") == "user"
        ), label

        # 2. Google Interactions: inside system_instruction, absent from user_input steps.
        g_sys, g_steps = google_interactions.input_steps(conv)
        assert g_sys is not None and "SECRET_ALPHA_RULE" in g_sys, label
        assert all(
            "SECRET_ALPHA_RULE" not in str(step)
            for step in g_steps if step.get("type") == "user_input"
        ), label

        # 3. Responses: role="system" item, absent from role="user" items.
        _, r_items = responses.items(conv)
        assert any(
            item.get("role") == "system" and "SECRET_ALPHA_RULE" in str(item.get("content", ""))
            for item in r_items
        ), label
        assert all(
            "SECRET_ALPHA_RULE" not in str(item.get("content", ""))
            for item in r_items if item.get("role") == "user"
        ), label


def test_r1_14_skills_project_id_trusted_dedup_concurrent_queue_and_real_compaction(
    paths, tmp_path,
):
    """Skills resolve project-only skills via project_id without workspace, ignore untrusted
    read_skill tool results when deduplicating, deduplicate concurrent queued submits, and
    survive a real compaction round even when the handoff model omits them."""
    from components.context import compaction

    proj_dir = tmp_path / "proj_r1_14"
    proj_dir.mkdir()
    _write_skill(proj_dir, "proj-only", "PROJECT_ONLY_RULE")

    entered = threading.Event()
    release = threading.Event()
    model_calls = [0]

    class HoldFirstAndCompact(ScriptedModel):
        def take(self, api, model, shown, options, kind, stream):
            model_calls[0] += 1
            if model_calls[0] == 1:
                entered.set()
                release.wait(10.0)
            return super().take(api, model, shown, options, kind, stream)

    model = HoldFirstAndCompact([
        {"content": "turn 1 done"},
        {"content": "turn 2 done"},
        {"content": "turn 3 done"},
        {"content": "Plain summary without any carry tags."},
    ])
    runtime = _build_full_runtime(paths, proj_dir, {"default": model})
    server = Server(runtime, paths)
    runtime.start()
    try:
        # 1. Register project and submit with project_id ONLY (no workspace).
        added = server.reply_to(
            "project/add",
            {"message": "project/add", "id": "r14-padd", "name": "P14", "root": str(proj_dir)},
            version.PROTOCOL,
        )
        assert added["ok"]
        pid = added["project"]["project_id"]

        sub1 = server.reply_to(
            "session/submit",
            {
                "message": "session/submit",
                "id": "r14-t1",
                "text": "first",
                "project_id": pid,
                "skills": ["proj-only"],
                "source": "cli",
            },
            version.PROTOCOL,
        )
        assert sub1["ok"]
        sid = sub1["session"]
        assert entered.wait(5.0)

        # 2. Queue two concurrent follow-ups requesting ["proj-only"] while Turn 1 holds.
        q1 = server.reply_to(
            "session/submit",
            {
                "message": "session/submit",
                "id": "r14-q1",
                "session": sid,
                "text": "queued one",
                "when_busy": "queue",
                "skills": ["proj-only"],
                "source": "cli",
            },
            version.PROTOCOL,
        )
        q2 = server.reply_to(
            "session/submit",
            {
                "message": "session/submit",
                "id": "r14-q2",
                "session": sid,
                "text": "queued two",
                "when_busy": "queue",
                "skills": ["proj-only"],
                "source": "cli",
            },
            version.PROTOCOL,
        )
        assert q1["ok"] and q2["ok"]
        release.set()
        settle(runtime)

        # Only Turn 1 attached proj-only; neither queued follow-up duplicated it.
        user_recs = [r for r in runtime.read_branch(sid) if entries.has(r.entry, "user_message")]
        invoked_counts = [
            sum(1 for e in (r.entry.entries or ()) if e.type == INVOKED and e.get("name") == "proj-only")
            for r in user_recs
        ]
        assert invoked_counts == [1, 0, 0]

        # 3. Real compaction round where model omits proj-only STILL carries it with declarative=True!
        lock = runtime.session_lock(sid)
        lock.acquire()
        try:
            sess = runtime.harness(sid, runtime.log(sid, lock))
            handoff_rec = compaction.compact(
                sess,
                at=1000,
                folder=tmp_path / "compaction_saved",
                limits=dict(runtime.live_settings()),
                reason="user",
            )
        finally:
            lock.release()
        reattached = [
            e for e in (handoff_rec.entry.entries or ())
            if e.type == "skills/reattached" and e.get("declarative") is True
        ]
        assert len(reattached) == 1
        assert [item["name"] for item in reattached[0].get("skills")] == ["proj-only"]

        # 4. Untrusted read_skill tool output does NOT satisfy declarative dedup.
        ws_other = tmp_path / "ws_r14_untrusted"
        ws_other.mkdir()
        _write_skill(ws_other, "alpha", "ALPHA_BODY")
        s_tool = server.reply_to(
            "session/start",
            {"message": "session/start", "id": "r14-s2", "title": "Untrusted", "source": "cli", "workspace": str(ws_other)},
            version.PROTOCOL,
        )["session"]
        log = runtime.log(s_tool)
        log.append(
            "tool",
            tool="read_skill",
            call="c-1",
            ran=True,
            result="ok",
            fields={"name": "alpha", "found_in": "project", "folder": str(ws_other)},
        )
        assert "alpha" not in runtime.services["skills"]._already_loaded_names(s_tool)
    finally:
        release.set()
        runtime.stop(2)


def test_current_read_keeps_nested_skill_provenance(paths, tmp_path):
    ws = tmp_path / "ws_r1_15"
    ws.mkdir()
    _write_skill(ws, "alpha", "ALPHA_P12_TEST")
    runtime = _build_full_runtime(
        paths, ws, {"default": ScriptedModel([{"content": "ok"}])},
    )
    server = Server(runtime, paths)
    runtime.start()
    try:
        res = server.reply_to(
            "session/submit",
            {
                "message": "session/submit",
                "id": "r15-sub",
                "text": "hello",
                "workspace": str(ws),
                "skills": ["alpha"],
                "source": "cli",
            },
            version.PROTOCOL,
        )
        assert res["ok"]
        sid = res["session"]
        settle(runtime)

        read_13 = server.reply_to(
            "session/read", {"message": "session/read", "session": sid}, version.PROTOCOL,
        )
        user_wire_13 = next(
            r for r in read_13["records"]
            if (r.get("entry") or {}).get("type") == "chat/user_message"
        )
        nested_13 = user_wire_13["entry"]["entries"]
        assert any(child.get("fields", {}).get("loaded_by") == "declarative" for child in nested_13)

        for name in ("session/read", "session/watch"):
            assert not server.reply_to(name, {"message": name, "session": sid}, 12)["ok"]
    finally:
        runtime.stop(2)


# ---------------------------------------------------------------------------
# R2 Audit Regression Tests (#1 - #14)
# ---------------------------------------------------------------------------


def test_r2_1_repair_steer_owner_and_running_targeted_stop_scoping(paths, tmp_path):
    """Caller A's earlier steer with id K cannot mark Caller B's turn K done on repair,
    and Caller A's targeted stop cannot cancel Caller B's running turn with the same id."""
    ws = tmp_path / "ws_r2_1"
    ws.mkdir()
    entered = threading.Event()
    release = threading.Event()

    class HoldBob(ScriptedModel):
        def take(self, api, model, shown, options, kind, stream):
            if not entered.is_set():
                entered.set()
                release.wait(10.0)
            return super().take(api, model, shown, options, kind, stream)

    runtime = _build_full_runtime(paths, ws, {"default": HoldBob([{"content": "ok"}, {"content": "ok2"}])})
    server = Server(runtime, paths)
    runtime.start()
    try:
        alice = _caller("alice")
        bob = _caller("bob")

        # 1. Alice logs a steer with id="k-shared"; Bob has an open inbox row with id="k-shared".
        sid = server.reply_to(
            "session/start",
            {"message": "session/start", "id": "r2-1-s", "title": "SteerScope", "source": "cli", "workspace": str(ws)},
            version.PROTOCOL,
        )["session"]
        lock = runtime.session_lock(sid)
        lock.acquire()
        try:
            log = runtime.log(sid, lock)
            log.append(
                "session", model="scripted", mode="workspace",
                settings={"model": "scripted", "mode": "workspace", "network": "on", "workspace": str(ws)},
                row=runtime.header_row_for(sid, runtime.store.session(sid)),
            )
            log.append(
                "user", inbox="k-shared", source="mcp", text="alice steer",
                steer=True, actor=alice.actor.to_dict(),
            )
        finally:
            lock.release()
        runtime.store.admit(
            "k-shared", sid, "user", "mcp",
            {"text": "bob turn", "actor": bob.actor.to_dict()},
            owner_key="caller:bob",
        )
        bob_row = runtime.store.inbox_row("k-shared", owner_key="caller:bob")
        runtime.repair(bob_row)
        after_bob = runtime.store.inbox_row("k-shared", owner_key="caller:bob")
        # Alice's steer must NOT have marked Bob's row done!
        assert after_bob["status"] == "queued"
        # Clear synthetic un-woken inbox row before running part 2.
        runtime.store.finish(bob_row["arrival"], sid, "idle")

        # 2. Running targeted stop on confined session: Alice cannot stop Bob's running turn "t-same".
        sandbox = runtime.services.get("sandbox")
        if sandbox is not None and sandbox.confinement_error() is None:
            conf_sid = server.reply_to(
                "session/start",
                {
                    "message": "session/start",
                    "id": "r2-1-conf",
                    "title": "ConfinedScope",
                    "source": "mcp",
                    "workspace": str(ws),
                    "confinement": "workspace-only",
                    "mode": "workspace",
                    "network": "off",
                    "model": "scripted",
                    "thinking_effort": "default",
                },
                version.PROTOCOL,
                principal=bob,
            )["session"]
            r_bob = server.reply_to(
                "session/submit",
                {
                    "message": "session/submit",
                    "id": "t-same",
                    "session": conf_sid,
                    "text": "bob running",
                    "source": "mcp",
                },
                version.PROTOCOL,
                principal=bob,
            )
            assert r_bob["ok"]
            assert entered.wait(5.0)
            st_alice = server.reply_to(
                "session/stop",
                {
                    "message": "session/stop",
                    "id": "stop-by-alice",
                    "session": conf_sid,
                    "turn": "t-same",
                    "source": "mcp",
                },
                version.PROTOCOL,
                principal=alice,
            )
            assert st_alice["ok"] is True
            assert st_alice["stopped"] is False
            release.set()
            settle(runtime)
    finally:
        release.set()
        runtime.stop(2)


def test_r2_2_session_set_atomic_commit_replay_on_post_commit_crash(paths, tmp_path, monkeypatch):
    """session/set persists its message_replies receipt inside the same SQLite transaction
    as sessions UPDATE, so a crash before outer keep_reply replays cleanly instead of CUT_OFF."""
    ws = tmp_path / "ws_r2_2"
    ws.mkdir()
    runtime = _build_full_runtime(paths, ws, {"default": ScriptedModel([{"content": "ok"}])})
    server = Server(runtime, paths)
    runtime.start()
    try:
        sid = server.reply_to(
            "session/start",
            {"message": "session/start", "id": "r2-2-start", "title": "SetAtom", "source": "cli", "workspace": str(ws)},
            version.PROTOCOL,
        )["session"]
        orig_keep = runtime.store.keep_reply

        def crash_keep(*_args, **_kwargs):
            raise RuntimeError("simulated_crash_after_set")

        monkeypatch.setattr(runtime.store, "keep_reply", crash_keep)

        # (a) Without expected_seq: outer keep_reply crashes, yet tx already committed state='done'.
        with pytest.raises(RuntimeError, match="simulated_crash_after_set"):
            server.reply_to(
                "session/set",
                {
                    "message": "session/set",
                    "id": "r2-2-set-1",
                    "session": sid,
                    "ask_policy": "return_to_caller",
                    "source": "cli",
                },
                version.PROTOCOL,
            )
        monkeypatch.setattr(runtime.store, "keep_reply", orig_keep)
        runtime.store.cut_off_replies()
        replay1 = server.reply_to(
            "session/set",
            {
                "message": "session/set",
                "id": "r2-2-set-1",
                "session": sid,
                "ask_policy": "return_to_caller",
                "source": "cli",
            },
            version.PROTOCOL,
        )
        assert replay1["ok"] is True
        assert replay1.get("replayed") is True
        assert replay1["effective_pins"]["ask_policy"] == "return_to_caller"

        # (b) With expected_seq (deferred claim): committed atomically in update_session tx too!
        monkeypatch.setattr(runtime.store, "keep_reply", crash_keep)
        res2 = server.reply_to(
            "session/set",
            {
                "message": "session/set",
                "id": "r2-2-set-2",
                "session": sid,
                "expected_seq": 0,
                "budget_weighted_tokens": 9000,
                "source": "cli",
            },
            version.PROTOCOL,
        )
        assert res2["ok"] is True
        monkeypatch.setattr(runtime.store, "keep_reply", orig_keep)
        runtime.store.cut_off_replies()
        replay2 = server.reply_to(
            "session/set",
            {
                "message": "session/set",
                "id": "r2-2-set-2",
                "session": sid,
                "expected_seq": 0,
                "budget_weighted_tokens": 9000,
                "source": "cli",
            },
            version.PROTOCOL,
        )
        assert replay2["ok"] is True
        assert replay2.get("replayed") is True
        assert replay2["effective_pins"]["budget_weighted_tokens"] == 9000
    finally:
        runtime.stop(2)


def test_store_refuses_unscoped_stop_fingerprints_without_repair(tmp_path):
    import sqlite3
    import time
    from server.admission import Admission
    from server.idempotency import MessageReplies, request_hash
    from server.store import Store

    db_path = tmp_path / "state.sqlite"
    alice = _caller("alice")
    human = _user()

    conn = sqlite3.connect(db_path)
    conn.executescript("""
        PRAGMA user_version = 8;
        CREATE TABLE sessions (
            id TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            source TEXT NOT NULL,
            model TEXT NOT NULL,
            mode TEXT NOT NULL,
            network TEXT NOT NULL DEFAULT 'on',
            workspace TEXT NOT NULL,
            confinement TEXT,
            state TEXT NOT NULL,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL,
            seen_seq INTEGER NOT NULL DEFAULT 0,
            seen_at REAL,
            end_seq INTEGER NOT NULL DEFAULT 0,
            archived INTEGER NOT NULL DEFAULT 0,
            switch TEXT,
            parent TEXT,
            forked_from TEXT,
            started_by TEXT,
            log_seq INTEGER NOT NULL DEFAULT 0,
            summary_revision INTEGER NOT NULL DEFAULT 0,
            commissioned_by TEXT,
            pins TEXT
        );
        CREATE TABLE inbox (
            arrival INTEGER PRIMARY KEY AUTOINCREMENT,
            id TEXT NOT NULL UNIQUE,
            session TEXT NOT NULL REFERENCES sessions(id),
            kind TEXT NOT NULL,
            source TEXT NOT NULL,
            payload TEXT NOT NULL,
            status TEXT NOT NULL,
            created_at REAL NOT NULL,
            resume_count INTEGER NOT NULL DEFAULT 0,
            clean_stop INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE asks (
            id TEXT PRIMARY KEY,
            session TEXT NOT NULL REFERENCES sessions(id),
            call TEXT NOT NULL,
            turn TEXT NOT NULL,
            tool TEXT NOT NULL,
            command TEXT NOT NULL,
            why TEXT NOT NULL,
            reason TEXT NOT NULL DEFAULT '',
            about TEXT,
            status TEXT NOT NULL,
            created_at REAL NOT NULL,
            closed_at REAL,
            reply TEXT,
            source TEXT,
            choice_labels TEXT,
            kind TEXT DEFAULT 'permission',
            storage_notice TEXT,
            requires_user INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE turn_receipts (
            id TEXT NOT NULL,
            session TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
            PRIMARY KEY (session, id)
        );
        CREATE TABLE message_replies (
            id TEXT PRIMARY KEY,
            message TEXT NOT NULL,
            request_hash TEXT NOT NULL,
            state TEXT NOT NULL,
            reply TEXT,
            created_at REAL NOT NULL
        );
    """)
    now = time.time()
    conn.execute(
        "INSERT INTO sessions (id, title, source, model, mode, network, workspace, "
        "commissioned_by, state, created_at, updated_at) "
        "VALUES ('s-alice', 'Alice', 'mcp', 'scripted', 'workspace', 'web', '/', ?, 'idle', ?, ?)",
        (json.dumps(alice.actor.to_dict()), now, now),
    )
    alice_start_req = {"message": "session/start", "id": "k-start", "title": "Alice", "source": "mcp"}
    conn.execute(
        "INSERT INTO message_replies (id, message, request_hash, state, reply, created_at) "
        "VALUES ('k-start', 'session/start', ?, 'done', ?, ?)",
        (request_hash(alice_start_req, principal=alice), json.dumps({"ok": True, "session": "s-alice"}), now),
    )
    # Non-session row whose owner cannot be looked up from sessions migrates to __legacy__.
    set_req = {"message": "setting/set", "id": "k-setting", "name": "x", "value": "1"}
    conn.execute(
        "INSERT INTO message_replies (id, message, request_hash, state, reply, created_at) "
        "VALUES ('k-setting', 'setting/set', ?, 'done', ?, ?)",
        (request_hash(set_req, principal=alice), json.dumps({"ok": True}), now),
    )
    # Base-era stop row whose fingerprint omitted expected_seq.
    import hashlib
    legacy = {"sid": "s-alice", "operation": "tree", "turn": None, "decline_ask": None,
              "principal": alice.owner_key, "source": "mcp"}
    legacy_fp = hashlib.sha256(json.dumps(legacy, sort_keys=True).encode()).hexdigest()[:32]
    conn.execute(
        "INSERT INTO inbox (id, session, kind, source, payload, status, created_at) "
        "VALUES ('old-stop', 's-alice', 'stop', 'mcp', ?, 'done', ?)",
        (json.dumps({"fingerprint": legacy_fp, "actor": alice.actor.to_dict(), "result": {"stopped": False}}), now),
    )
    conn.commit()
    conn.close()

    before = db_path.read_bytes()
    with pytest.raises(ValueError, match="zero update"):
        Store(db_path)
    assert db_path.read_bytes() == before
    assert not list(tmp_path.glob("state.sqlite-*"))


def test_r2_4_connection_deliveries_stamps_mcp_and_cli_sources(paths, tmp_path):
    """Connection.deliveries stamps source (and actor) matching Connection.send, so
    Connection(source='mcp') queries its own caller namespace rather than human ''."""
    from client.connection import Connection

    ws = tmp_path / "ws_r2_4"
    ws.mkdir()
    runtime = _build_full_runtime(
        paths, ws, {"default": ScriptedModel([{"content": "ok"}])},
    )
    srv = Server(runtime, paths)
    ready = threading.Event()
    thread = threading.Thread(target=srv.serve, kwargs={"ready": ready}, daemon=True)
    thread.start()
    assert ready.wait(5.0)
    try:
        conn_mcp = Connection(paths, source="mcp")
        conn_cli = Connection(paths, source="cli")
        ack = conn_mcp.send("hello from mcp", workspace=str(ws))
        sid = ack["session"]
        msg_id = ack["id"]
        settle(runtime)
        assert conn_mcp.deliveries(sid, [msg_id]) == {msg_id: "done"}
        assert conn_cli.deliveries(sid, [msg_id]) == {}
    finally:
        srv.stop()
        thread.join(timeout=5)


def test_r2_5_after_fork_oserror_preserves_committed_receipt_and_journal_two_fields(
    paths, tmp_path, monkeypatch,
):
    """Post-commit after_fork OSError does not corrupt or overwrite a committed fork receipt,
    and worktrees journal stores separate request_owner and request_id fields."""
    from components.worktrees import journal

    repo = tmp_path / "repo_r2_5"
    _init_git_repo(repo)
    runtime = _build_full_runtime(
        paths, repo, {"default": ScriptedModel([{"content": "p1"}, {"content": "f1"}])},
    )
    server = Server(runtime, paths)
    runtime.start()
    try:
        p = server.reply_to(
            "session/submit",
            {
                "message": "session/submit",
                "id": "r2-5:colon:id",
                "text": "parent",
                "workspace": str(repo),
                "worktree": True,
                "source": "cli",
            },
            version.PROTOCOL,
        )
        assert p["ok"]
        parent_sid = p["session"]
        settle(runtime)

        # Verify worktrees journal stored separate request_owner and request_id (no colon join).
        entries_map = journal.read_entries(paths.worktrees_journal)
        assert entries_map
        item = next(iter(entries_map.values()))
        assert "request_key" not in item
        assert item["request_id"] == "r2-5:colon:id"
        assert isinstance(item["request_owner"], str)
        _, found = journal.find_by_request(
            paths.worktrees_journal, item["request_owner"], "r2-5:colon:id",
        )
        assert found is not None and found["session"] == parent_sid

        # Inject OSError in after_fork after SQLite committed the fork + receipt.
        first_service = next(iter(runtime.services.values()))
        monkeypatch.setattr(
            first_service,
            "after_fork",
            lambda *_a, **_kw: (_ for _ in ()).throw(OSError("simulated hardlink failure")),
        )
        forked = server.reply_to(
            "session/fork",
            {"message": "session/fork", "id": "r2-5-fork", "session": parent_sid, "source": "cli"},
            version.PROTOCOL,
        )
        assert forked["ok"] is True
        replay = server.reply_to(
            "session/fork",
            {"message": "session/fork", "id": "r2-5-fork", "session": parent_sid, "source": "cli"},
            version.PROTOCOL,
        )
        assert replay["ok"] is True
        assert replay.get("replayed") is True
        assert replay["session"]["id"] == forked["session"]["id"]
    finally:
        runtime.stop(2)


def test_r2_7_continue_turn_with_pinned_skill_and_stale_expected_seq_first(
    paths, tmp_path, monkeypatch,
):
    """session/continue works cleanly with a newly pinned skill (PreparedMessage.payload) and
    returns seq_advanced before running model_pin/skills preflight when expected_seq is stale."""
    ws = tmp_path / "ws_r2_7"
    ws.mkdir()
    _write_skill(ws, "alpha", "ALPHA_ON_CONTINUE")
    entered = threading.Event()
    release = threading.Event()

    class HoldFirst(ScriptedModel):
        def take(self, api, model, shown, options, kind, stream):
            if not entered.is_set():
                entered.set()
                release.wait(10.0)
            return super().take(api, model, shown, options, kind, stream)

    runtime = _build_full_runtime(
        paths, ws, {"default": HoldFirst([{"content": "cut"}, {"content": "continued ok"}])},
    )
    server = Server(runtime, paths)
    runtime.start()
    try:
        sid = send(runtime, "start", workspace=str(ws))["session"]
        assert entered.wait(5.0)
        server.reply_to(
            "session/stop",
            {"message": "session/stop", "id": "r2-7-stop", "session": sid, "source": "cli"},
            version.PROTOCOL,
        )
        release.set()
        settle(runtime)

        # Pin skill "alpha" + An explicit pin for the continue turn.
        st = server.reply_to(
            "session/set",
            {
                "message": "session/set",
                "id": "r2-7-set",
                "session": sid,
                "skills": ["alpha"],
                "model": "scripted",
                "source": "cli",
            },
            version.PROTOCOL,
        )
        assert st["ok"]

        # Stale expected_seq=0 returns seq_advanced EVEN IF model_pin validation would fail!
        orig_validate = runtime.validate_model_selection
        monkeypatch.setattr(
            runtime,
            "validate_model_selection",
            lambda *_a, **_kw: (_ for _ in ()).throw(Refused("vanished")),
        )
        stale = server.reply_to(
            "session/continue",
            {
                "message": "session/continue",
                "id": "r2-7-stale",
                "session": sid,
                "expected_seq": 0,
                "source": "cli",
            },
            version.PROTOCOL,
        )
        assert stale["ok"] is True
        assert stale["status"] == "seq_advanced"
        assert stale["events"]

        # Restore validation and continue with current seq -> attaches pinned skill alpha cleanly!
        monkeypatch.setattr(runtime, "validate_model_selection", orig_validate)
        cur_seq = runtime.read_branch(sid)[-1].seq
        cont = server.reply_to(
            "session/continue",
            {
                "message": "session/continue",
                "id": "r2-7-cont",
                "session": sid,
                "expected_seq": cur_seq,
                "source": "cli",
            },
            version.PROTOCOL,
        )
        assert cont["ok"] is True
        assert cont["admitted"] is True
        settle(runtime)
        cont_recs = [r for r in runtime.read_branch(sid) if r.entry.get("continue") is True]
        assert cont_recs
        assert any(
            e.type == INVOKED and e.get("name") == "alpha" and e.get("loaded_by") == "declarative"
            for e in (cont_recs[-1].entry.entries or ())
        )
    finally:
        release.set()
        runtime.stop(2)


def test_r2_8_concurrent_session_set_and_submit_revision_retry_succeeds(
    paths, tmp_path, monkeypatch,
):
    """When session/set bumps switch_revision between model_pin pre-check and state.lock,
    admit_to_session creates a fresh tree_stop_gate.shared() on retry and succeeds cleanly."""
    ws = tmp_path / "ws_r2_8"
    ws.mkdir()
    runtime = _build_full_runtime(
        paths, ws, {"default": ScriptedModel([{"content": "ok"}])},
    )
    server = Server(runtime, paths)
    runtime.start()
    try:
        sid = server.reply_to(
            "session/start",
            {
                "message": "session/start",
                "id": "r2-8-start",
                "title": "RetryRace",
                "source": "cli",
                "workspace": str(ws),
                "model": "scripted",
            },
            version.PROTOCOL,
        )["session"]

        orig_validate = runtime.admission._validate_existing_selection
        calls = [0]

        def bump_once(target_sid):
            rev, checked = orig_validate(target_sid)
            calls[0] += 1
            if calls[0] == 1:
                # Simulate concurrent session/set bumping switch_revision before state.lock.
                set_res = server.reply_to(
                    "session/set",
                    {
                        "message": "session/set",
                        "id": "r2-8-concurrent-set",
                        "session": target_sid,
                        "network": "on",
                        "source": "cli",
                    },
                    version.PROTOCOL,
                )
                assert set_res["ok"] is True
            return rev, checked

        monkeypatch.setattr(runtime.admission, "_validate_existing_selection", bump_once)
        sub = server.reply_to(
            "session/submit",
            {
                "message": "session/submit",
                "id": "r2-8-sub",
                "session": sid,
                "text": "after retry",
                "source": "cli",
            },
            version.PROTOCOL,
        )
        assert sub["ok"] is True
        assert sub["admitted"] is True
        assert calls[0] == 2
        settle(runtime)
    finally:
        runtime.stop(2)


def test_r2_9_parked_turn_persists_original_pins_across_restart_and_effective_pins_confinement(
    paths, tmp_path,
):
    """Restarting while parked recovers the original turn's ask_policy from asks.turn_pins
    (not a retuned next-turn DB ask_policy), and effective_pins includes confinement."""
    ws = tmp_path / "ws_r2_9"
    ws.mkdir()
    model1 = ScriptedModel([
        {"tools": [("run_command", {"command": "echo first", "outside_sandbox": True})]},
    ])
    runtime = _build_full_runtime(paths, ws, {"default": model1})
    server = Server(runtime, paths)
    runtime.start()
    try:
        # 1. Verify confinement appears in effective_pins on confined sessions (stripped in v12).
        sandbox = runtime.services.get("sandbox")
        if sandbox is not None and sandbox.confinement_error() is None:
            csid = server.reply_to(
                "session/start",
                {
                    "message": "session/start",
                    "id": "r2-9-conf",
                    "title": "ConfPins",
                    "source": "cli",
                    "workspace": str(ws),
                    "confinement": "workspace-only",
                    "mode": "workspace",
                    "network": "off",
                    "model": "scripted",
                    "thinking_effort": "default",
                },
                version.PROTOCOL,
            )["session"]
            cread = server.reply_to(
                "session/read", {"message": "session/read", "session": csid}, version.PROTOCOL,
            )
            assert cread["effective_pins"]["confinement"] == "workspace-only"
            assert "effective_pins" in cread

        # 2. Park Turn 1 under ask_policy='park_for_user', then retune DB to 'return_to_caller'.
        p = server.reply_to(
            "session/submit",
            {
                "message": "session/submit",
                "id": "r2-9-t1",
                "text": "park me",
                "workspace": str(ws),
                "mode": "workspace",
                "ask_policy": "park_for_user",
                "source": "cli",
            },
            version.PROTOCOL,
        )
        assert p["ok"]
        sid = p["session"]
        settle(runtime)
        ask1 = runtime.store.open_ask(sid)
        assert ask1 is not None and ask1["turn_pins"] is not None

        ret = server.reply_to(
            "session/set",
            {
                "message": "session/set",
                "id": "r2-9-retune",
                "session": sid,
                "ask_policy": "return_to_caller",
                "source": "cli",
            },
            version.PROTOCOL,
        )
        assert ret["ok"]
    finally:
        runtime.stop(2)

    # 3. Reboot fresh Runtime (zero in-memory active_turn_pins) and answer ask1!
    model2 = ScriptedModel([
        {"tools": [("run_command", {"command": "echo second", "outside_sandbox": True})]},
        {"content": "finished"},
    ])
    runtime2 = _build_full_runtime(paths, ws, {"default": model2})
    server2 = Server(runtime2, paths)
    runtime2.start()
    try:
        ans1 = server2.reply_to(
            "session/submit",
            {
                "message": "session/submit",
                "id": "r2-9-ans1",
                "session": sid,
                "text": "yes",
                "reply_to": ask1["id"],
                "choice": "yes",
                "source": "cli",
            },
            version.PROTOCOL,
        )
        assert ans1["ok"]
        settle(runtime2)
        # Must STILL park on ask2 under original park_for_user (NOT blocked_on_approval)!
        ask2 = runtime2.store.open_ask(sid)
        assert ask2 is not None and ask2["id"] != ask1["id"]
    finally:
        runtime2.stop(2)


def test_r2_10_fork_and_submit_enforces_inherited_budget_and_timeout_ceilings(paths, tmp_path):
    """Fork-and-submit fails closed when explicit budget_weighted_tokens or timeout_seconds
    exceeds the parent's inherited ceiling, and inherits the ceiling when omitted."""
    ws = tmp_path / "ws_r2_10"
    ws.mkdir()
    runtime = _build_full_runtime(
        paths, ws, {"default": ScriptedModel([{"content": "p1"}, {"content": "c1"}])},
    )
    server = Server(runtime, paths)
    runtime.start()
    try:
        p = server.reply_to(
            "session/submit",
            {
                "message": "session/submit",
                "id": "r2-10-p",
                "text": "parent",
                "workspace": str(ws),
                "budget_weighted_tokens": 1000,
                "timeout_seconds": 15,
                "source": "cli",
            },
            version.PROTOCOL,
        )
        assert p["ok"]
        parent = p["session"]
        settle(runtime)
        row = runtime.store.session(parent)
        pins = json.loads(row["pins"])
        pins["ceiling"] = {"budget_weighted_tokens": 1000, "timeout_seconds": 15.0}
        runtime.store.update_session(parent, pins=json.dumps(pins))

        # Widening budget fails closed!
        bad_budget = server.reply_to(
            "session/submit",
            {
                "message": "session/submit",
                "id": "r2-10-bad-b",
                "fork_session_id": parent,
                "text": "too big budget",
                "budget_weighted_tokens": 2000,
                "source": "cli",
            },
            version.PROTOCOL,
        )
        assert bad_budget["ok"] is False

        # Widening timeout fails closed!
        bad_timeout = server.reply_to(
            "session/submit",
            {
                "message": "session/submit",
                "id": "r2-10-bad-t",
                "fork_session_id": parent,
                "text": "too big timeout",
                "timeout_seconds": 30,
                "source": "cli",
            },
            version.PROTOCOL,
        )
        assert bad_timeout["ok"] is False

        # Within ceiling succeeds and enforces inherited ceiling!
        good = server.reply_to(
            "session/submit",
            {
                "message": "session/submit",
                "id": "r2-10-good",
                "fork_session_id": parent,
                "text": "within ceiling",
                "budget_weighted_tokens": 800,
                "source": "cli",
            },
            version.PROTOCOL,
        )
        assert good["ok"] is True
        settle(runtime)
        child_read = server.reply_to(
            "session/read", {"message": "session/read", "session": good["session"]}, version.PROTOCOL,
        )
        assert child_read["effective_pins"]["budget_weighted_tokens"] == 800
        assert child_read["effective_pins"]["timeout_seconds"] == 15.0
    finally:
        runtime.stop(2)


def test_r2_11_and_12_blocked_on_approval_damaged_tail_and_clean_recovery_usage_tokens(
    paths, tmp_path,
):
    """Both clean-tail AND damaged-tail recovery of blocked_on_approval preserve pending_ask
    and recover exact non-zero billable assistant_reply token counts into usage."""
    import sqlite3

    ws = tmp_path / "ws_r2_11_12"
    ws.mkdir()
    model = ScriptedModel([
        {
            "tools": [("run_command", {"command": "echo gated", "outside_sandbox": True})],
            "prompt_tokens": 210,
            "cached_tokens": 30,
            "completion_tokens": 55,
        },
    ])
    runtime = _build_full_runtime(paths, ws, {"default": model})
    server = Server(runtime, paths)
    runtime.start()
    try:
        res = server.reply_to(
            "session/submit",
            {
                "message": "session/submit",
                "id": "r2-11-sub",
                "text": "trigger approval",
                "workspace": str(ws),
                "mode": "workspace",
                "ask_policy": "return_to_caller",
                "source": "cli",
            },
            version.PROTOCOL,
        )
        assert res["ok"]
        sid = res["session"]
        settle(runtime)
        orig_end = runtime.read_branch(sid)[-1].entry
        assert orig_end.get("outcome") == "blocked_on_approval"
        orig_ask = entries.thaw(orig_end.get("pending_ask"))
        assert orig_ask is not None
    finally:
        runtime.stop(2)

    log_path = paths.sessions / f"{sid}.jsonl"
    orig_lines = log_path.read_text(encoding="utf-8").splitlines()
    assert '"sessions/turn_end"' in orig_lines[-1]
    pre_end_text = "\n".join(orig_lines[:-1]) + "\n"

    # (a) Clean-tail recovery: sums exact persisted reply tokens (210/30/55)!
    log_path.write_text(pre_end_text, encoding="utf-8")
    conn = sqlite3.connect(paths.db)
    conn.execute("UPDATE inbox SET status = 'delivered' WHERE session = ? AND id = 'r2-11-sub'", (sid,))
    conn.execute("UPDATE sessions SET state = 'running', log_seq = 0, end_seq = 0 WHERE id = ?", (sid,))
    conn.execute("DELETE FROM turn_receipts WHERE session = ?", (sid,))
    conn.commit()
    conn.close()

    rt_clean = _build_full_runtime(paths, ws, {"default": ScriptedModel([])})
    rt_clean.start()
    try:
        settle(rt_clean)
        end_clean = rt_clean.read_branch(sid)[-1].entry
        assert end_clean.get("outcome") == "blocked_on_approval"
        assert entries.thaw(end_clean.get("pending_ask")) == orig_ask
        u_clean = end_clean.get("usage")
        assert u_clean["input_tokens"] == 210
        assert u_clean["cached_tokens"] == 30
        assert u_clean["output_tokens"] == 55
    finally:
        rt_clean.stop(2)

    # (b) Damaged-tail recovery (torn garbage line after closure): preserves blocked_on_approval + pending_ask + usage!
    log_path.write_text(pre_end_text + '{"seq": 999, "broken": ', encoding="utf-8")
    conn = sqlite3.connect(paths.db)
    conn.execute("UPDATE inbox SET status = 'delivered' WHERE session = ? AND id = 'r2-11-sub'", (sid,))
    conn.execute("UPDATE sessions SET state = 'running', log_seq = 0, end_seq = 0 WHERE id = ?", (sid,))
    conn.execute("DELETE FROM turn_receipts WHERE session = ?", (sid,))
    conn.commit()
    conn.close()

    rt_dmg = _build_full_runtime(paths, ws, {"default": ScriptedModel([])})
    rt_dmg.start()
    try:
        settle(rt_dmg)
        end_dmg = rt_dmg.read_branch(sid)[-1].entry
        assert end_dmg.get("outcome") == "blocked_on_approval"
        assert entries.thaw(end_dmg.get("pending_ask")) == orig_ask
        u_dmg = end_dmg.get("usage")
        assert u_dmg["input_tokens"] == 210
        assert u_dmg["cached_tokens"] == 30
        assert u_dmg["output_tokens"] == 55
    finally:
        rt_dmg.stop(2)


def test_r2_13_slash_skill_does_not_suppress_later_declarative_skill_injection(paths, tmp_path):
    """An earlier slash-command /alpha load does NOT suppress a later explicit declarative
    skills=['alpha'] injection into the provider system/instruction channel."""
    from components.model.apis import chat_completions, google_interactions

    ws = tmp_path / "ws_r2_13"
    ws.mkdir()
    _write_skill(ws, "alpha", "DECLARATIVE_CHANNEL_BODY")
    runtime = _build_full_runtime(
        paths, ws, {"default": ScriptedModel([{"content": "slash ok"}, {"content": "decl ok"}])},
    )
    server = Server(runtime, paths)
    runtime.start()
    try:
        # Turn 1: slash invocation /alpha.
        t1 = server.reply_to(
            "session/submit",
            {"message": "session/submit", "id": "r2-13-t1", "text": "/alpha run", "workspace": str(ws), "source": "cli"},
            version.PROTOCOL,
        )
        assert t1["ok"]
        sid = t1["session"]
        settle(runtime)

        # Turn 2: explicit declarative skills=["alpha"] MUST still attach loaded_by="declarative"!
        t2 = server.reply_to(
            "session/submit",
            {
                "message": "session/submit",
                "id": "r2-13-t2",
                "session": sid,
                "text": "now declarative",
                "skills": ["alpha"],
                "source": "cli",
            },
            version.PROTOCOL,
        )
        assert t2["ok"]
        settle(runtime)
        user_recs = [r for r in runtime.read_branch(sid) if entries.has(r.entry, "user_message")]
        decl_children = [
            e for e in (user_recs[1].entry.entries or ())
            if e.type == INVOKED and e.get("loaded_by") == "declarative" and e.get("name") == "alpha"
        ]
        assert len(decl_children) == 1

        # Verify declarative injection lands in system/instruction channel on Chat Completions & Google!
        conv = [r.entry for r in runtime.read_branch(sid)]
        cc = chat_completions.messages(conv)
        assert cc[0]["role"] == "system"
        assert "DECLARATIVE_CHANNEL_BODY" in cc[0]["content"]
        g_sys, _ = google_interactions.input_steps(conv)
        assert g_sys is not None and "DECLARATIVE_CHANNEL_BODY" in g_sys
    finally:
        runtime.stop(2)


def test_r2_14_tight_budget_compaction_aborts_instead_of_dropping_pinned_declarative_skill():
    """fit_carried reserves budget for mandatory declarative carry first, drops optional carry
    when tight, and raises CompactionFailed rather than silently dropping a pinned declarative skill."""
    from types import SimpleNamespace
    from components.context import compaction
    from components.skills.entries import reattached_entry

    mandatory = reattached_entry(
        [{"name": "pinned", "found_in": "project", "folder": "/tmp", "source": "declarative"}],
        ["A" * 400],
        [],
        declarative=True,
    )
    optional = reattached_entry(
        [{"name": "opt", "found_in": "project", "folder": "/tmp", "source": "tool"}],
        ["B" * 400],
        [],
        declarative=False,
    )
    # 1. Tight model bound that cannot fit even mandatory declarative skill -> aborts cleanly!
    tiny_model = SimpleNamespace(
        name="tiny-model",
        server=SimpleNamespace(
            request_context_window=150,
            max_input_tokens=150,
            max_output_tokens=50,
        ),
    )
    tiny_session = SimpleNamespace(model=tiny_model)
    with pytest.raises(compaction.CompactionFailed, match="Pinned declarative skills"):
        compaction.fit_carried(
            tiny_session, (mandatory, optional), base_tokens=80, tail=(), tokens=lambda s: len(s) // 4,
        )

    # 2. Medium bound where mandatory fits (100 tokens) + base (80) = 180, but optional pushes over!
    medium_model = SimpleNamespace(
        name="medium-model",
        server=SimpleNamespace(
            request_context_window=260,
            max_input_tokens=220,
            max_output_tokens=50,
        ),
    )
    medium_session = SimpleNamespace(model=medium_model)
    kept = compaction.fit_carried(
        medium_session, (mandatory, optional), base_tokens=80, tail=(), tokens=lambda s: len(s) // 4,
    )
    assert kept == (mandatory,)


def test_a1_1_targeted_stop_parked_ask_and_unfinished_stop_owner_scoped(paths, tmp_path):
    """Targeted stop on a parked ask or unfinished-stop recovery matches (owner_key, turn)
    so Caller A targeting K never declines or cancels Caller B's turn K."""
    import time

    ws = tmp_path / "ws_a1_1"
    ws.mkdir()
    model = ScriptedModel([
        {"tools": [("run_command", {"command": "echo hi", "outside_sandbox": True})]},
        {"content": "done"},
    ])
    runtime = _build_full_runtime(paths, ws, {"default": model})
    server = Server(runtime, paths)
    runtime.start()
    try:
        alice = _caller("alice")
        bob = _caller("bob")
        started = server.reply_to(
            "session/start",
            {
                "message": "session/start",
                "id": "a1-1-start",
                "title": "ParkedScope",
                "source": "mcp",
                "workspace": str(ws),
                "mode": "workspace",
                "ask_policy": "park_for_user",
                "network": "off",
                "model": "scripted",
                "thinking_effort": "default",
            },
            version.PROTOCOL,
            principal=bob,
        )
        assert started["ok"]
        sid = started["session"]
        r_bob = server.reply_to(
            "session/submit",
            {
                "message": "session/submit",
                "id": "k-park",
                "session": sid,
                "text": "park bob",
                "source": "mcp",
            },
            version.PROTOCOL,
            principal=bob,
        )
        assert r_bob["ok"]
        deadline = time.time() + 5.0
        while time.time() < deadline and runtime.store.open_ask(sid) is None:
            time.sleep(0.02)
        ask = runtime.store.open_ask(sid)
        assert ask is not None
        assert ask["turn"] == "k-park"
        assert ask["turn_owner"] == "caller:bob"
        # Exercise the confined parked-turn stop path (_stop_confined_waiting).
        runtime.store.update_session(sid, confinement="workspace-only")

        # Alice targeting Bob's parked turn "k-park" must NOT decline Bob's ask!
        st_alice = server.reply_to(
            "session/stop",
            {
                "message": "session/stop",
                "id": "stop-alice-park",
                "session": sid,
                "turn": "k-park",
                "source": "mcp",
            },
            version.PROTOCOL,
            principal=alice,
        )
        assert st_alice["ok"] is True
        assert st_alice["stopped"] is False
        assert runtime.store.open_ask(sid) is not None

        # Unfinished-stop recovery owned by Alice must NOT signal Bob's running turn "k-park".
        from types import SimpleNamespace
        ctrl = SimpleNamespace(stop=threading.Event(), stop_detail=None, stop_actor=None)
        state = runtime.state(sid)
        with state.lock:
            state.running = (ctrl, {"id": "k-park", "owner_key": "caller:bob"})
        try:
            fake_row = {"status": "done", "arrival": 999}
            runtime.admission._recover_unfinished_targeted_stop(
                sid, "rec-alice", "mcp", fake_row, {}, "k-park", None, [],
                fingerprint="fp", actor=alice.actor.to_dict(),
                stop_detail=None, settle_timeout_seconds=0.5, owner_key="caller:alice",
            )
            assert not ctrl.stop.is_set()
        finally:
            with state.lock:
                state.running = None

        # Bob's own targeted stop declines Bob's parked turn cleanly.
        st_bob = server.reply_to(
            "session/stop",
            {
                "message": "session/stop",
                "id": "stop-bob-park",
                "session": sid,
                "turn": "k-park",
                "source": "mcp",
            },
            version.PROTOCOL,
            principal=bob,
        )
        assert st_bob["ok"] is True
        assert st_bob["stopped"] is True
        assert runtime.store.open_ask(sid) is None
        settle(runtime)
    finally:
        runtime.stop(2)


def test_a1_5_staged_fork_replay_and_read_promote_and_strict_journal_schema(paths, tmp_path):
    """Early fork replay and immediate session/read both promote `.fork.tmp` idempotently,
    and worktrees journal strictly matches separate (request_owner, request_id) fields."""
    from components.worktrees import journal

    ws = tmp_path / "ws_a1_5"
    ws.mkdir()
    runtime = _build_full_runtime(
        paths, ws, {"default": ScriptedModel([{"content": "p1"}, {"content": "f1"}, {"content": "f2"}])},
    )
    server = Server(runtime, paths)
    runtime.start()
    try:
        p = server.reply_to(
            "session/submit",
            {"message": "session/submit", "id": "a1-5-p", "text": "parent", "workspace": str(ws), "source": "cli"},
            version.PROTOCOL,
        )
        assert p["ok"]
        parent_sid = p["session"]
        settle(runtime)

        f1 = server.reply_to(
            "session/submit",
            {
                "message": "session/submit",
                "id": "a1-5-f1",
                "text": "fork one",
                "fork_session_id": parent_sid,
                "source": "cli",
            },
            version.PROTOCOL,
        )
        assert f1["ok"]
        child1 = f1["session"]
        settle(runtime)

        # Simulate pre-promotion window: move child1.jsonl back to .child1.fork.tmp and clear harness cache.
        final1 = paths.sessions / f"{child1}.jsonl"
        staged1 = paths.sessions / f".{child1}.fork.tmp"
        final1.rename(staged1)
        runtime.state(child1).harness = None

        # 1. Early replay via session/submit promotes .fork.tmp before returning child1!
        replay1 = server.reply_to(
            "session/submit",
            {
                "message": "session/submit",
                "id": "a1-5-f1",
                "text": "fork one",
                "fork_session_id": parent_sid,
                "source": "cli",
            },
            version.PROTOCOL,
        )
        assert replay1["ok"] and replay1["admitted"] is False and replay1["session"] == child1
        assert final1.exists() and not staged1.exists()

        # 2. Immediate session/read on a staged .fork.tmp promotes and returns full history!
        final1.rename(staged1)
        runtime.state(child1).harness = None
        read1 = server.reply_to("session/read", {"message": "session/read", "session": child1}, version.PROTOCOL)
        assert read1["ok"]
        assert len(read1["records"]) >= 2
        assert final1.exists() and not staged1.exists()

        # 3. Journal strictly matches separate (request_owner, request_id), ignoring legacy request_key.
        jpath = paths.worktrees / ".journal.json"
        journal.upsert_entry(
            jpath, "op-legacy", {"state": "active", "session": "s-old", "request_key": "caller:a:k1"},
        )
        assert journal.find_by_request(jpath, "caller:a", "k1") == (None, None)
        journal.upsert_entry(
            jpath, "op-new", {"state": "active", "session": "s-new", "request_owner": "caller:a", "request_id": "k1"},
        )
        op_id, entry = journal.find_by_request(jpath, "caller:a", "k1")
        assert op_id == "op-new" and entry["session"] == "s-new"
    finally:
        runtime.stop(2)


def test_a1_9_resumed_parked_turn_persists_turn_pins_across_second_park_and_restart(paths, tmp_path):
    """Resuming a parked turn repopulates active_turn_pins so a 2nd park in the same turn
    also persists turn_pins and survives a 2nd server restart with original ask_policy."""
    import time

    ws = tmp_path / "ws_a1_9"
    ws.mkdir()
    script = [
        {"tools": [("run_command", {"command": "echo first", "outside_sandbox": True})]},
        {"tools": [("run_command", {"command": "echo second", "outside_sandbox": True})]},
        {"content": "both approved"},
    ]
    rt1 = _build_full_runtime(paths, ws, {"default": ScriptedModel(script)})
    srv1 = Server(rt1, paths)
    rt1.start()
    try:
        sub = srv1.reply_to(
            "session/submit",
            {
                "message": "session/submit",
                "id": "a1-9-t1",
                "text": "two asks",
                "workspace": str(ws),
                "mode": "workspace",
                "ask_policy": "park_for_user",
                "source": "cli",
            },
            version.PROTOCOL,
        )
        assert sub["ok"]
        sid = sub["session"]
        deadline = time.time() + 5.0
        while time.time() < deadline and rt1.store.open_ask(sid) is None:
            time.sleep(0.02)
        ask1 = rt1.store.open_ask(sid)
        assert ask1 is not None and ask1["turn_pins"] is not None

        # Retune next-turn ask_policy mid-park to return_to_caller.
        rt_set = srv1.reply_to(
            "session/set",
            {
                "message": "session/set",
                "id": "a1-9-set",
                "session": sid,
                "ask_policy": "return_to_caller",
                "source": "cli",
            },
            version.PROTOCOL,
        )
        assert rt_set["ok"]
    finally:
        rt1.stop(2)

    # Restart #1: answer Ask #1 -> turn must STILL park on Ask #2 and persist turn_pins!
    rt2 = _build_full_runtime(paths, ws, {"default": ScriptedModel(script[1:])})
    srv2 = Server(rt2, paths)
    rt2.start()
    try:
        ask1_re = rt2.store.open_ask(sid)
        assert ask1_re is not None and ask1_re["turn_pins"] is not None
        ans1 = srv2.reply_to(
            "session/submit",
            {
                "message": "session/submit",
                "id": "a1-9-ans1",
                "session": sid,
                "text": "yes",
                "reply_to": ask1_re["id"],
                "choice": "yes",
                "source": "cli",
            },
            version.PROTOCOL,
        )
        assert ans1["ok"]
        deadline = time.time() + 5.0
        ask2 = None
        while time.time() < deadline:
            cur = rt2.store.open_ask(sid)
            if cur is not None and cur["id"] != ask1_re["id"]:
                ask2 = cur
                break
            time.sleep(0.02)
        assert ask2 is not None
        assert ask2["turn_pins"] is not None
        assert json.loads(ask2["turn_pins"]).get("ask_policy") == "park_for_user"
    finally:
        rt2.stop(2)

    # Restart #2: Ask #2 retains turn_pins and answering it finishes the turn cleanly!
    rt3 = _build_full_runtime(paths, ws, {"default": ScriptedModel(script[2:])})
    srv3 = Server(rt3, paths)
    rt3.start()
    try:
        ask2_re = rt3.store.open_ask(sid)
        assert ask2_re is not None and ask2_re["id"] == ask2["id"]
        assert ask2_re["turn_pins"] is not None
        ans2 = srv3.reply_to(
            "session/submit",
            {
                "message": "session/submit",
                "id": "a1-9-ans2",
                "session": sid,
                "text": "yes",
                "reply_to": ask2_re["id"],
                "choice": "yes",
                "source": "cli",
            },
            version.PROTOCOL,
        )
        assert ans2["ok"]
        settle(rt3)
        end = rt3.read_branch(sid)[-1]
        assert entries.has(end.entry, "turn_end")
        assert end.entry.get("outcome") == "answered"
    finally:
        rt3.stop(2)


def test_a1_12_targeted_stop_confined_parked_turn_uses_reference_price_weights(paths, tmp_path):
    """Targeted stop declining a confined parked turn passes header accounting settings so
    turn_weighted_tokens uses real reference prices (140.0) instead of 1x fallback (110.0)."""
    import time

    ws = tmp_path / "ws_a1_12"
    ws.mkdir()
    models_toml = paths.home / "models.toml"
    models_toml.write_text(
        models_toml.read_text(encoding="utf-8") + "reference_price = [0.25, 1.0, 4.0]\n",
        encoding="utf-8",
    )
    priced_model = ScriptedModel([
        {
            "tools": [("run_command", {"command": "echo billed", "outside_sandbox": True})],
            "prompt_tokens": 100,
            "completion_tokens": 10,
            "cached_tokens": 0,
        },
    ])
    runtime = _build_full_runtime(paths, ws, {"default": priced_model})
    server = Server(runtime, paths)
    runtime.start()
    try:
        started = server.reply_to(
            "session/start",
            {
                "message": "session/start",
                "id": "a1-12-start",
                "title": "PricedStop",
                "source": "cli",
                "workspace": str(ws),
                "mode": "workspace",
                "ask_policy": "park_for_user",
                "network": "off",
                "model": "scripted",
                "thinking_effort": "default",
            },
            version.PROTOCOL,
        )
        assert started["ok"]
        sid = started["session"]
        sub = server.reply_to(
            "session/submit",
            {
                "message": "session/submit",
                "id": "a1-12-turn",
                "session": sid,
                "text": "billed tool",
                "source": "cli",
            },
            version.PROTOCOL,
        )
        assert sub["ok"]
        deadline = time.time() + 5.0
        while time.time() < deadline and runtime.store.open_ask(sid) is None:
            time.sleep(0.02)
        assert runtime.store.open_ask(sid) is not None
        runtime.store.update_session(sid, confinement="workspace-only")

        st = server.reply_to(
            "session/stop",
            {
                "message": "session/stop",
                "id": "a1-12-stop",
                "session": sid,
                "turn": "a1-12-turn",
                "source": "cli",
            },
            version.PROTOCOL,
        )
        assert st["ok"] and st["stopped"] is True
        settle(runtime)
        end = runtime.read_branch(sid)[-1]
        assert entries.has(end.entry, "turn_end")
        assert end.entry.get("outcome") == "declined"
        usage = end.entry.get("usage")
        assert usage["input_tokens"] == 100
        assert usage["output_tokens"] == 10
        assert usage["weighted_tokens"] == 140.0
    finally:
        runtime.stop(2)


def test_a1_13_fork_submit_omitted_fork_seq_dedups_only_copied_prefix(paths, tmp_path):
    """When parent turn 1 settles and active turn 2 loads skill `alpha`, fork-and-submit with
    omitted fork_seq deduplicates only against the copied settled prefix and injects `alpha`."""
    ws = tmp_path / "ws_a1_13"
    ws.mkdir()
    _write_skill(ws, "alpha", "ALPHA_FORK_PREFIX_RULE")
    t2_entered = threading.Event()
    t2_release = threading.Event()
    calls = {"n": 0}

    class HoldSecondTurn(ScriptedModel):
        def take(self, api, model, shown, options, kind, stream):
            calls["n"] += 1
            if calls["n"] == 2:
                t2_entered.set()
                t2_release.wait(10.0)
            return super().take(api, model, shown, options, kind, stream)

    runtime = _build_full_runtime(
        paths,
        ws,
        {"default": HoldSecondTurn([{"content": "p-t1"}, {"content": "p-t2"}, {"content": "child-t1"}])},
    )
    server = Server(runtime, paths)
    runtime.start()
    try:
        # Turn 1 settles WITHOUT alpha.
        t1 = server.reply_to(
            "session/submit",
            {"message": "session/submit", "id": "a1-13-p1", "text": "turn 1", "workspace": str(ws), "source": "cli"},
            version.PROTOCOL,
        )
        assert t1["ok"]
        parent_sid = t1["session"]
        settle(runtime)

        # Turn 2 loads declarative alpha and holds mid-turn.
        t2 = server.reply_to(
            "session/submit",
            {
                "message": "session/submit",
                "id": "a1-13-p2",
                "session": parent_sid,
                "text": "turn 2",
                "skills": ["alpha"],
                "source": "cli",
            },
            version.PROTOCOL,
        )
        assert t2["ok"]
        assert t2_entered.wait(5.0)

        # Fork-and-submit with omitted fork_seq + skills=["alpha"] copies ONLY turn 1 -> injects alpha!
        forked = server.reply_to(
            "session/submit",
            {
                "message": "session/submit",
                "id": "a1-13-child",
                "fork_session_id": parent_sid,
                "text": "child work",
                "skills": ["alpha"],
                "source": "cli",
            },
            version.PROTOCOL,
        )
        assert forked["ok"]
        child_sid = forked["session"]
        t2_release.set()
        settle(runtime)

        child_users = [r for r in runtime.read_branch(child_sid) if entries.has(r.entry, "user_message")]
        assert any(
            e.type == INVOKED and e.get("name") == "alpha" and e.get("loaded_by") == "declarative"
            for e in (child_users[-1].entry.entries or ())
        )
    finally:
        t2_release.set()
        runtime.stop(2)


def test_a1_14_compaction_preserves_admitted_verbatim_body_when_skill_file_deleted(paths, tmp_path):
    """When a mandatory declarative skill file is deleted on disk before compaction,
    Skills.compaction_carry preserves the already-admitted verbatim body instead of 'unavailable'."""
    import shutil
    from components.skills.found import SkillFolders
    from components.skills.hooks import Skills

    ws = tmp_path / "ws_a1_14"
    ws.mkdir()
    _write_skill(ws, "ephemeral", "EPHEMERAL_VERBATIM_SECRET_BODY")
    runtime = _build_full_runtime(paths, ws, {"default": ScriptedModel([{"content": "ok"}])})
    server = Server(runtime, paths)
    runtime.start()
    try:
        sub = server.reply_to(
            "session/submit",
            {
                "message": "session/submit",
                "id": "a1-14-t1",
                "text": "use ephemeral",
                "workspace": str(ws),
                "skills": ["ephemeral"],
                "source": "cli",
            },
            version.PROTOCOL,
        )
        assert sub["ok"]
        sid = sub["session"]
        settle(runtime)
        records = runtime.read_branch(sid)

        # Delete the skill file from disk before compaction!
        shutil.rmtree(ws / ".agents" / "skills" / "ephemeral")
        hook = Skills(SkillFolders(ws, runtime.services["skills"].own), pinned_skills=("ephemeral",))
        carried = hook.compaction_carry(
            None, None, records, (), {}, selected_names=[],
        )
        assert len(carried) == 1
        entry = carried[0]
        assert entry.get("declarative") is True
        assert list(entry.get("unavailable") or ()) == []
        assert "EPHEMERAL_VERBATIM_SECRET_BODY" in (entry.get("text") or "")
        assert any(s.get("name") == "ephemeral" for s in (entry.get("skills") or ()))
    finally:
        runtime.stop(2)


def test_protocol_12_cannot_read_other_callers_deliveries(paths, tmp_path):
    ws = tmp_path / "ws_a1_4"
    ws.mkdir()
    runtime = _build_full_runtime(
        paths,
        ws,
        {"default": ScriptedModel([{"content": "m1"}, {"content": "a1"}, {"content": "b1"}])},
    )
    server = Server(runtime, paths)
    runtime.start()
    try:
        alice = _caller("alice")
        bob = _caller("bob")
        # 1. MCP submission owned by integration:mcp.
        m1 = server.reply_to(
            "session/submit",
            {
                "message": "session/submit",
                "id": "mcp-only-1",
                "text": "from mcp",
                "workspace": str(ws),
                "source": "mcp",
            },
            version.PROTOCOL,
        )
        assert m1["ok"]
        sid = m1["session"]
        settle(runtime)

        d12_one = server.reply_to(
            "session/deliveries",
            {"message": "session/deliveries", "session": sid, "ids": ["mcp-only-1"]},
            12,
        )
        assert not d12_one["ok"] and "deliveries" not in d12_one

        # 2. Both Alice and Bob submit "shared-id" in the same session -> ambiguous!
        ra = server.reply_to(
            "session/submit",
            {"message": "session/submit", "id": "shared-id", "session": sid, "text": "alice", "source": "mcp"},
            version.PROTOCOL,
            principal=alice,
        )
        assert ra["ok"]
        settle(runtime)
        rb = server.reply_to(
            "session/submit",
            {"message": "session/submit", "id": "shared-id", "session": sid, "text": "bob", "source": "mcp"},
            version.PROTOCOL,
            principal=bob,
        )
        assert rb["ok"]
        settle(runtime)

        d12_amb = server.reply_to(
            "session/deliveries",
            {"message": "session/deliveries", "session": sid, "ids": ["mcp-only-1", "shared-id"]},
            12,
        )
        assert not d12_amb["ok"] and "deliveries" not in d12_amb
    finally:
        runtime.stop(2)
