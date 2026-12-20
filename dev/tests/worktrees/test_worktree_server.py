"""Integration tests for worktrees in server, runtime, subagents, rebuild, and Protocol 12."""

import json
import sqlite3
import subprocess
import threading
from contextlib import closing
from pathlib import Path

import pytest

import assembly
import home_update
import paths
from components.worktrees import service as wt_service_mod
from dev.evalkit.scripted import ScriptedModel
from protocol import version
from server.main import build_runtime
from server.server import Server


def _git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    )


def _init_repo(path):
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-b", "main")
    _git(path, "config", "user.email", "test@example.com")
    _git(path, "config", "user.name", "Test User")
    (path / "file.txt").write_text("initial\n")
    (path / "sub").mkdir()
    (path / "sub" / "data.txt").write_text("sub\n")
    _git(path, "add", ".")
    _git(path, "commit", "-m", "initial")
    return _git(path, "rev-parse", "HEAD").stdout.strip()


def _make_server(tmp_path, monkeypatch, *, reply_text="done"):
    zero_home = tmp_path / "zero-home"
    zero_home.mkdir(parents=True, exist_ok=True)
    (zero_home / "models.toml").write_text("[ollama]\ncontext_window = 128000\n")
    monkeypatch.setenv("ZERO_HOME", str(zero_home))
    p = paths.Paths(zero_home)

    def make_session(sid, info, log=None, ask=None):
        return assembly.server_session(
            p,
            sid,
            info,
            log=log,
            ask=ask,
            client=ScriptedModel([{"text": reply_text}] * 8),
            instructions=None,
            workspace_writes=True,
        )

    rt = build_runtime(p, make_session, model="scripted")
    rt.start()
    srv = Server(rt, p)
    return srv, rt, p


def test_start_submit_replay_concurrent_and_rollback(tmp_path, monkeypatch):
    srv, rt, p = _make_server(tmp_path, monkeypatch)
    repo = tmp_path / "repo"
    base_sha = _init_repo(repo)
    try:
        # 1. session/start with worktree=True + idempotent replay creates 1 worktree.
        req = {
            "message": "session/start",
            "protocol": version.PROTOCOL,
            "id": "start-wt-1",
            "title": "wt start",
            "source": "cli",
            "workspace": str(repo),
            "worktree": True,
        }
        r1 = srv.reply_to("session/start", req, version.PROTOCOL)
        r2 = srv.reply_to("session/start", req, version.PROTOCOL)
        assert r1["ok"] is True
        assert r2["ok"] is True and r2["replayed"] is True
        assert r2["session"] == r1["session"]
        wt_dirs = list(p.worktrees.iterdir())
        assert len(wt_dirs) == 1

        # Ceiling prevents widening workspace outside the worktree.
        bad_set = srv.reply_to(
            "session/set",
            {
                "message": "session/set",
                "protocol": version.PROTOCOL,
                "id": "set-widen",
                "session": r1["session"],
                "workspace": str(repo),
            },
            version.PROTOCOL,
        )
        assert bad_set["ok"] is False
        assert "ceiling" in bad_set["error"]

        # 2. Validation failure after worktree creation rolls back cleanly.
        bad_start = srv.reply_to(
            "session/start",
            {
                "message": "session/start",
                "protocol": version.PROTOCOL,
                "id": "start-wt-fail",
                "title": "bad pins",
                "source": "cli",
                "workspace": str(repo),
                "worktree": "feature/should-rollback",
                "writable_paths": [str(repo)],
            },
            version.PROTOCOL,
        )
        assert bad_start["ok"] is False
        assert len(list(p.worktrees.iterdir())) == 1
        branches = _git(repo, "for-each-ref", "--format=%(refname:short)", "refs/heads").stdout.splitlines()
        assert "feature/should-rollback" not in branches

        # 3. Concurrent identical session/submit with same id creates strictly 1 worktree.
        barrier = threading.Barrier(4)
        results = []

        def worker():
            barrier.wait()
            results.append(
                srv.reply_to(
                    "session/submit",
                    {
                        "message": "session/submit",
                        "protocol": version.PROTOCOL,
                        "id": "submit-race-1",
                        "text": "hello worktree",
                        "source": "cli",
                        "workspace": str(repo),
                        "worktree": True,
                    },
                    version.PROTOCOL,
                )
            )

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=15)
        rt.wait(timeout=10)

        assert all(item["ok"] for item in results)
        sids = {item["session"] for item in results}
        assert len(sids) == 1
        assert sum(1 for item in results if item["admitted"]) == 1
        # Total worktrees on disk: 1 from session/start + 1 from submit-race-1.
        assert len(list(p.worktrees.iterdir())) == 2

        # 4. Passing worktree=True on an existing session is refused.
        refused = srv.reply_to(
            "session/submit",
            {
                "message": "session/submit",
                "protocol": version.PROTOCOL,
                "id": "submit-existing-wt",
                "session": next(iter(sids)),
                "text": "follow up",
                "source": "cli",
                "worktree": True,
            },
            version.PROTOCOL,
        )
        assert refused["ok"] is False
        assert "new session" in refused["error"]
        assert len(list(p.worktrees.iterdir())) == 2

        # 5. session/list annotates worktree summary.
        listed = srv.reply_to(
            "session/list",
            {"message": "session/list", "protocol": version.PROTOCOL},
            version.PROTOCOL,
        )
        by_id = {row["id"]: row for row in listed["sessions"]}
        assert by_id[r1["session"]]["worktree"]["base_sha"] == base_sha
        assert by_id[r1["session"]]["worktree"]["cleaned"] is False
    finally:
        rt.stop(timeout=5)


def test_git_state_outside_state_lock_and_non_git_zero_subprocesses(tmp_path, monkeypatch):
    srv, rt, _ = _make_server(tmp_path, monkeypatch)
    repo = tmp_path / "repo"
    base_sha = _init_repo(repo)
    plain = tmp_path / "plain"
    plain.mkdir()
    try:
        lock_observed_free = []
        orig_collect = wt_service_mod.collect_git_state

        def spying_collect(workspace, *, base_sha=None, **kwargs):
            # Verify state.lock for every session is NOT held when git runs.
            for state in rt.states.values():
                acquired = state.lock.acquire(blocking=False)
                lock_observed_free.append(acquired)
                if acquired:
                    state.lock.release()
            return orig_collect(workspace, base_sha=base_sha, **kwargs)

        monkeypatch.setattr(wt_service_mod, "collect_git_state", spying_collect)

        # Git managed worktree turn stamps git_state on turn_end and session/read.
        sub = srv.reply_to(
            "session/submit",
            {
                "message": "session/submit",
                "protocol": version.PROTOCOL,
                "id": "git-turn-1",
                "text": "check git state",
                "source": "cli",
                "workspace": str(repo),
                "worktree": True,
            },
            version.PROTOCOL,
        )
        assert sub["ok"] is True
        sid = sub["session"]
        assert rt.wait(timeout=10)
        assert lock_observed_free and all(lock_observed_free)

        read = srv.reply_to(
            "session/read",
            {"message": "session/read", "protocol": version.PROTOCOL, "session": sid},
            version.PROTOCOL,
        )
        assert read["ok"] is True
        assert read["git_state"]["head_sha"] == base_sha
        assert read["git_state"]["base_sha"] == base_sha
        assert read["git_state"]["dirty"] is False
        assert read["worktree"]["cleaned"] is False
        turn_ends = [
            rec for rec in read["records"] if rec["entry"]["type"] == "sessions/turn_end"
        ]
        assert len(turn_ends) == 1
        assert turn_ends[0]["entry"]["fields"]["git_state"]["head_sha"] == base_sha

        # Non-Git workspace: 0 git subprocesses, git_state is None.
        monkeypatch.setattr(wt_service_mod, "collect_git_state", orig_collect)
        from components.worktrees import git_state as gs_mod

        def forbid_git(*args, **kwargs):
            raise AssertionError("git must not be spawned for non-Git workspace")

        monkeypatch.setattr(gs_mod.subprocess, "run", forbid_git)
        plain_sub = srv.reply_to(
            "session/submit",
            {
                "message": "session/submit",
                "protocol": version.PROTOCOL,
                "id": "plain-turn-1",
                "text": "plain workspace",
                "source": "cli",
                "workspace": str(plain),
            },
            version.PROTOCOL,
        )
        assert plain_sub["ok"] is True
        plain_sid = plain_sub["session"]
        assert rt.wait(timeout=10)

        plain_read = srv.reply_to(
            "session/read",
            {"message": "session/read", "protocol": version.PROTOCOL, "session": plain_sid},
            version.PROTOCOL,
        )
        assert plain_read["ok"] is True
        assert plain_read["git_state"] is None
        assert plain_read["worktree"] is None
        plain_ends = [
            rec for rec in plain_read["records"] if rec["entry"]["type"] == "sessions/turn_end"
        ]
        assert "git_state" not in (plain_ends[0]["entry"].get("fields") or {})
    finally:
        rt.stop(timeout=5)


def test_cleanup_expected_seq_rebuild_and_protocol12(tmp_path, monkeypatch):
    srv, rt, p = _make_server(tmp_path, monkeypatch)
    repo = tmp_path / "repo"
    _init_repo(repo)
    try:
        # Protocol 12 clients are refused worktree & cleanup_worktree.
        v12_start = srv.reply_to(
            "session/start",
            {
                "message": "session/start",
                "protocol": 12,
                "id": "v12-wt",
                "title": "old",
                "source": "cli",
                "workspace": str(repo),
                "worktree": True,
            },
            12,
        )
        assert v12_start["ok"] is False
        assert v12_start["error"] == "this server reads protocols 15 to 15, not 12"

        v12_cleanup = srv.reply_to(
            "session/cleanup_worktree",
            {
                "message": "session/cleanup_worktree",
                "protocol": 12,
                "id": "v12-clean",
                "session": "any",
            },
            12,
        )
        assert v12_cleanup["ok"] is False
        assert v12_cleanup["error"] == "this server reads protocols 15 to 15, not 12"

        # Create a managed worktree session and run a turn.
        sub = srv.reply_to(
            "session/submit",
            {
                "message": "session/submit",
                "protocol": version.PROTOCOL,
                "id": "clean-turn-1",
                "text": "hello",
                "source": "cli",
                "workspace": str(repo),
                "worktree": True,
            },
            version.PROTOCOL,
        )
        sid = sub["session"]
        assert rt.wait(timeout=10)

        for name in ("session/read", "session/list"):
            refused = srv.reply_to(name, {"message": name, "session": sid, "protocol": 12}, 12)
            assert refused["ok"] is False
            assert "protocols 15 to 15" in refused["error"]
            assert not {"sessions", "records", "worktree", "git_state"} & refused.keys()

        # Current replies include worktree status.
        current_read = srv.reply_to(
            "session/read",
            {"message": "session/read", "protocol": version.PROTOCOL, "session": sid},
            version.PROTOCOL,
        )
        assert current_read["ok"] and current_read["records"]

        current_list = srv.reply_to(
            "session/list",
            {"message": "session/list", "protocol": version.PROTOCOL},
            version.PROTOCOL,
        )
        assert any(row.get("worktree") for row in current_list["sessions"])

        wt_path = Path(current_read["worktree"]["path"])
        wt_branch = current_read["worktree"]["branch"]
        last_seq = current_read["records"][-1]["seq"]

        # Stale expected_seq aborts cleanly without consuming msg_id.
        stale = srv.reply_to(
            "session/cleanup_worktree",
            {
                "message": "session/cleanup_worktree",
                "protocol": version.PROTOCOL,
                "id": "cleanup-1",
                "session": sid,
                "expected_seq": 0,
            },
            version.PROTOCOL,
        )
        assert stale["ok"] is True
        assert stale["status"] == "seq_advanced"
        assert stale["current_seq"] == last_seq
        assert wt_path.exists()

        # Make a commit in the worktree -> keep_branch defaults to True.
        (wt_path / "file.txt").write_text("committed change\n")
        _git(wt_path, "add", "file.txt")
        _git(wt_path, "commit", "-m", "agent commit")

        cleaned = srv.reply_to(
            "session/cleanup_worktree",
            {
                "message": "session/cleanup_worktree",
                "protocol": version.PROTOCOL,
                "id": "cleanup-1",
                "session": sid,
                "expected_seq": last_seq,
            },
            version.PROTOCOL,
        )
        assert cleaned["ok"] is True
        assert cleaned["cleaned"] is True
        assert cleaned["commits_ahead"] == 1
        assert cleaned["branch_kept"] is True
        assert not wt_path.exists()
        branches = _git(repo, "for-each-ref", "--format=%(refname:short)", "refs/heads").stdout.splitlines()
        assert wt_branch in branches

        # Delete state.sqlite completely and verify rebuild restores session_worktrees + cleaned state.
        rt.stop(timeout=5)
        p.db.unlink()
        for suffix in ("-wal", "-shm"):
            Path(f"{p.db}{suffix}").unlink(missing_ok=True)

        srv2, rt2, _ = _make_server(tmp_path, monkeypatch)
        try:
            read2 = srv2.reply_to(
                "session/read",
                {"message": "session/read", "protocol": version.PROTOCOL, "session": sid},
                version.PROTOCOL,
            )
            assert read2["ok"] is True
            assert read2["worktree"] is not None
            assert read2["worktree"]["branch"] == wt_branch
            assert read2["worktree"]["cleaned"] is True
            assert read2["worktree"]["branch_kept"] is True
            assert read2["worktree"]["commits_ahead"] == 1
        finally:
            rt2.stop(timeout=5)
    finally:
        if rt.accepting:
            rt.stop(timeout=5)


def test_subagent_inherits_managed_worktree_and_delete_preserves_parent_wt(tmp_path, monkeypatch):
    srv, rt, p = _make_server(tmp_path, monkeypatch)
    repo = tmp_path / "repo"
    _init_repo(repo)
    try:
        sub = srv.reply_to(
            "session/submit",
            {
                "message": "session/submit",
                "protocol": version.PROTOCOL,
                "id": "parent-wt-1",
                "text": "start parent",
                "source": "cli",
                "workspace": str(repo),
                "worktree": True,
            },
            version.PROTOCOL,
        )
        parent_sid = sub["session"]
        assert rt.wait(timeout=10)

        parent_row = rt.store.session(parent_sid)
        parent_pins = json.loads(parent_row["pins"])
        wt_meta = parent_pins["managed_worktree"]
        wt_sub = Path(wt_meta["path"]) / "sub"

        # Spawn a child subagent narrowed to `sub/` inside the managed worktree.
        subagents = rt.services["subagents"]
        parent_sess = rt.harness(parent_sid)
        child_sid, problem = subagents.start(
            parent_sid,
            parent_sess,
            "inspect sub",
            "fresh",
            "child worker",
            1,
            writable_paths=[str(wt_sub)],
        )
        assert problem is None, problem
        assert rt.wait(timeout=10)

        child_row = rt.store.session(child_sid)
        child_pins = json.loads(child_row["pins"])
        assert child_pins["managed_worktree"] == wt_meta
        assert child_pins["writable_paths"] == [str(wt_sub)]
        assert child_row["workspace"] == wt_meta["path"]

        # Deleting the child subagent must NOT delete the parent's worktree.
        rt.delete(child_sid)
        assert Path(wt_meta["path"]).is_dir()

        # Deleting the parent session cleans up its clean worktree.
        rt.delete(parent_sid)
        assert not Path(wt_meta["path"]).exists()
    finally:
        rt.stop(timeout=5)


def test_cleanup_refuses_dirty_or_busy_and_submit_rolls_back_on_db_error(tmp_path, monkeypatch):
    srv, rt, p = _make_server(tmp_path, monkeypatch)
    repo = tmp_path / "repo"
    _init_repo(repo)
    try:
        # Register a Project on repo and verify a worktree session auto-matches it.
        added_proj = srv.reply_to(
            "project/add",
            {
                "message": "project/add",
                "protocol": version.PROTOCOL,
                "id": "add-proj-1",
                "root": str(repo),
                "name": "Demo",
            },
            version.PROTOCOL,
        )
        assert added_proj["ok"] is True
        proj_id = added_proj["project"]["project_id"]

        sub = srv.reply_to(
            "session/submit",
            {
                "message": "session/submit",
                "protocol": version.PROTOCOL,
                "id": "busy-wt-1",
                "text": "hello",
                "source": "cli",
                "workspace": str(repo),
                "worktree": True,
            },
            version.PROTOCOL,
        )
        sid = sub["session"]
        assert rt.wait(timeout=10)

        listed = srv.reply_to(
            "session/list",
            {"message": "session/list", "protocol": version.PROTOCOL},
            version.PROTOCOL,
        )
        row = next(r for r in listed["sessions"] if r["id"] == sid)
        assert row["project_id"] == proj_id
        assert row["worktree"] is not None
        wt_path = Path(row["worktree"]["path"])

        # Dirty worktree refused unless force=True.
        (wt_path / "file.txt").write_text("uncommitted\n")
        dirty_refused = srv.reply_to(
            "session/cleanup_worktree",
            {
                "message": "session/cleanup_worktree",
                "protocol": version.PROTOCOL,
                "id": "clean-dirty-refused",
                "session": sid,
            },
            version.PROTOCOL,
        )
        assert dirty_refused["ok"] is False
        assert "uncommitted changes" in dirty_refused["error"]
        assert wt_path.is_dir()

        # Simulate active runner on session -> cleanup refused cleanly.
        state = rt.state(sid)
        with state.lock:
            rt.hold_runner(state, threading.current_thread())
        try:
            busy_refused = srv.reply_to(
                "session/cleanup_worktree",
                {
                    "message": "session/cleanup_worktree",
                    "protocol": version.PROTOCOL,
                    "id": "clean-busy-refused",
                    "session": sid,
                    "force": True,
                },
                version.PROTOCOL,
            )
            assert busy_refused["ok"] is False
            assert "running or waiting" in busy_refused["error"]
        finally:
            with state.lock:
                rt.let_go(state, leaving=False)

        # Force cleanup succeeds on dirty worktree once idle.
        forced = srv.reply_to(
            "session/cleanup_worktree",
            {
                "message": "session/cleanup_worktree",
                "protocol": version.PROTOCOL,
                "id": "clean-dirty-force",
                "session": sid,
                "force": True,
            },
            version.PROTOCOL,
        )
        assert forced["ok"] is True and forced["cleaned"] is True
        assert not wt_path.exists()

        # Forced DB error during session/submit rolls back newly created worktree + branch.
        before_wt_dirs = set(p.worktrees.iterdir())
        before_branches = set(
            _git(repo, "for-each-ref", "--format=%(refname:short)", "refs/heads").stdout.splitlines()
        )
        orig_admit = rt.store.admit

        def boom_admit(*args, **kwargs):
            raise RuntimeError("simulated DB rollback")

        monkeypatch.setattr(rt.store, "admit", boom_admit)
        try:
            failed = srv.reply_to(
                "session/submit",
                {
                    "message": "session/submit",
                    "protocol": version.PROTOCOL,
                    "id": "submit-db-boom",
                    "text": "should rollback",
                    "source": "cli",
                    "workspace": str(repo),
                    "worktree": "feature/db-rollback",
                },
                version.PROTOCOL,
            )
            assert failed["ok"] is False
        finally:
            monkeypatch.setattr(rt.store, "admit", orig_admit)

        assert set(p.worktrees.iterdir()) == before_wt_dirs
        after_branches = set(
            _git(repo, "for-each-ref", "--format=%(refname:short)", "refs/heads").stdout.splitlines()
        )
        assert after_branches == before_branches
    finally:
        rt.stop(timeout=5)


def test_journal_boot_reconciliation_disarm_rollback_and_sharing_reservations(tmp_path, monkeypatch):
    from components.worktrees import journal, worktree as wt_mod
    from components.worktrees.git_state import GitStateError

    srv, rt, p = _make_server(tmp_path, monkeypatch)
    repo = tmp_path / "repo"
    base_sha = _init_repo(repo)
    try:
        # 1. Dispatch failure after commit must NOT roll back a committed worktree (#8).
        orig_dispatch = rt.dispatch

        def fail_dispatch(sid):
            raise RuntimeError("simulated post-commit dispatch boom")

        monkeypatch.setattr(rt, "dispatch", fail_dispatch)
        try:
            res = srv.reply_to(
                "session/submit",
                {
                    "message": "session/submit",
                    "protocol": version.PROTOCOL,
                    "id": "dispatch-boom-1",
                    "text": "hello",
                    "source": "cli",
                    "workspace": str(repo),
                    "worktree": True,
                },
                version.PROTOCOL,
            )
            assert res["ok"] is False
        finally:
            monkeypatch.setattr(rt, "dispatch", orig_dispatch)
        # Committed session and its worktree survive the post-commit dispatch error.
        wt_rows = rt.store.query("SELECT * FROM session_worktrees")
        assert len(wt_rows) == 1
        assert Path(wt_rows[0]["path"]).is_dir()
        # Let the queued turn finish cleanly.
        rt.dispatch(wt_rows[0]["session"])
        assert rt.wait(timeout=10)
        owner_sid = wt_rows[0]["session"]
        wt_path = Path(wt_rows[0]["path"])

        # 2. User fork inherits base_sha (#14) and blocks cleanup while busy (#11).
        forked = srv.reply_to(
            "session/fork",
            {
                "message": "session/fork",
                "protocol": version.PROTOCOL,
                "id": "fork-wt-1",
                "session": owner_sid,
            },
            version.PROTOCOL,
        )
        assert forked["ok"] is True
        fork_sid = forked["session"]["id"]

        fork_read = srv.reply_to(
            "session/read",
            {"message": "session/read", "protocol": version.PROTOCOL, "session": fork_sid},
            version.PROTOCOL,
        )
        assert fork_read["ok"] is True
        assert fork_read["git_state"]["base_sha"] == base_sha

        # While the user fork is busy, cleanup on owner is refused.
        fork_state = rt.state(fork_sid)
        with fork_state.lock:
            rt.hold_runner(fork_state, threading.current_thread())
        try:
            busy_by_fork = srv.reply_to(
                "session/cleanup_worktree",
                {
                    "message": "session/cleanup_worktree",
                    "protocol": version.PROTOCOL,
                    "id": "clean-while-fork-busy",
                    "session": owner_sid,
                },
                version.PROTOCOL,
            )
            assert busy_by_fork["ok"] is False
            assert "running or waiting" in busy_by_fork["error"]
        finally:
            with fork_state.lock:
                rt.let_go(fork_state, leaving=False)

        # 3. Stale expected_seq on a busy owner returns status="seq_advanced" BEFORE busy (#11).
        owner_state = rt.state(owner_sid)
        with owner_state.lock:
            rt.hold_runner(owner_state, threading.current_thread())
        try:
            stale_while_busy = srv.reply_to(
                "session/cleanup_worktree",
                {
                    "message": "session/cleanup_worktree",
                    "protocol": version.PROTOCOL,
                    "id": "clean-stale-busy",
                    "session": owner_sid,
                    "expected_seq": 0,
                },
                version.PROTOCOL,
            )
            assert stale_while_busy["ok"] is True
            assert stale_while_busy["status"] == "seq_advanced"
        finally:
            with owner_state.lock:
                rt.let_go(owner_state, leaving=False)

        # 4. GitStateError on session/read preserves history and exposes git_state_error (#15).
        orig_collect = wt_service_mod.collect_git_state

        def fail_collect(*args, **kwargs):
            raise GitStateError("simulated git failure")

        monkeypatch.setattr(wt_service_mod, "collect_git_state", fail_collect)
        try:
            bad_read = srv.reply_to(
                "session/read",
                {"message": "session/read", "protocol": version.PROTOCOL, "session": owner_sid},
                version.PROTOCOL,
            )
            assert bad_read["ok"] is True
            assert bad_read["records"]
            assert bad_read["git_state"] is None
            assert "simulated git failure" in bad_read["git_state_error"]
            refused = srv.reply_to("session/read", {"session": owner_sid, "protocol": 12}, 12)
            assert refused["ok"] is False
            assert refused["error"] == "this server reads protocols 15 to 15, not 12"
            assert not {"worktree", "git_state", "git_state_error"} & refused.keys()
            assert "simulated git failure" not in json.dumps(refused)

        finally:
            monkeypatch.setattr(wt_service_mod, "collect_git_state", orig_collect)

        # 5. Cleanup owner worktree -> subsequent admit/fork on sharing sessions refused (#11).
        cleaned = srv.reply_to(
            "session/cleanup_worktree",
            {
                "message": "session/cleanup_worktree",
                "protocol": version.PROTOCOL,
                "id": "clean-owner-done",
                "session": owner_sid,
            },
            version.PROTOCOL,
        )
        assert cleaned["ok"] is True and cleaned["cleaned"] is True
        assert not wt_path.exists()

        refused_admit = srv.reply_to(
            "session/submit",
            {
                "message": "session/submit",
                "protocol": version.PROTOCOL,
                "id": "admit-after-clean",
                "session": fork_sid,
                "text": "too late",
                "source": "cli",
            },
            version.PROTOCOL,
        )
        assert refused_admit["ok"] is False
        assert "cleaned up" in refused_admit["error"]

        refused_fork = srv.reply_to(
            "session/fork",
            {
                "message": "session/fork",
                "protocol": version.PROTOCOL,
                "id": "fork-after-clean",
                "session": owner_sid,
            },
            version.PROTOCOL,
        )
        assert refused_fork["ok"] is False
        assert "cleaned up" in refused_fork["error"]

        # 6. Pre-existing branch preserved on session/delete (#13).
        _git(repo, "branch", "feature/keep-me")
        pre_start = srv.reply_to(
            "session/start",
            {
                "message": "session/start",
                "protocol": version.PROTOCOL,
                "id": "start-preexisting-branch",
                "title": "preexisting",
                "source": "cli",
                "workspace": str(repo),
                "worktree": "feature/keep-me",
            },
            version.PROTOCOL,
        )
        assert pre_start["ok"] is True
        rt.delete(pre_start["session"])
        branches = _git(repo, "for-each-ref", "--format=%(refname:short)", "refs/heads").stdout.splitlines()
        assert "feature/keep-me" in branches

        # 7. Boot reconciliation cleans leftover "creating" orphan AND finishes interrupted "cleaning" (#7/#12).
        orphan = wt_mod.create_worktree(repo, p.worktrees, worktree_spec="feature/orphan-boot")
        journal.upsert_entry(
            p.worktrees_journal,
            "orphan-op-1",
            {
                "state": "creating",
                "session": None,
                "target_dir": orphan.path,
                "repo_root": orphan.repo_root,
                "common_dir": orphan.common_dir,
                "branch": orphan.branch,
                "created_branch": True,
                "source_head_sha": orphan.base_sha,
            },
        )
        interrupted_start = srv.reply_to(
            "session/submit",
            {
                "message": "session/submit",
                "protocol": version.PROTOCOL,
                "id": "interrupted-clean-1",
                "text": "for interrupted cleanup",
                "source": "cli",
                "workspace": str(repo),
                "worktree": True,
            },
            version.PROTOCOL,
        )
        interrupted_sid = interrupted_start["session"]
        assert rt.wait(timeout=10)
        interrupted_row = rt.services["worktrees"]._row(interrupted_sid)
        interrupted_meta = wt_service_mod._row_to_managed(interrupted_row)
        op_id, entry = journal.find_by_session(p.worktrees_journal, interrupted_sid)
        journal.upsert_entry(
            p.worktrees_journal,
            op_id,
            {
                **entry,
                "state": "cleaning",
                "session": interrupted_sid,
                "meta": interrupted_meta.to_dict(),
                "keep_branch": False,
                "force": False,
                "expected_tip_sha": interrupted_meta.base_sha,
                "commits_ahead": 0,
            },
        )

        rt.stop(timeout=5)
        srv2, rt2, _ = _make_server(tmp_path, monkeypatch)
        try:
            # Orphan "creating" worktree + branch removed at boot.
            assert not Path(orphan.path).exists()
            branches_after = _git(repo, "for-each-ref", "--format=%(refname:short)", "refs/heads").stdout.splitlines()
            assert "feature/orphan-boot" not in branches_after
            assert "orphan-op-1" not in journal.read_entries(p.worktrees_journal)

            # Interrupted "cleaning" worktree finished + DB updated + journal marked cleaned.
            assert not Path(interrupted_meta.path).exists()
            assert interrupted_meta.branch not in branches_after
            read_after = srv2.reply_to(
                "session/read",
                {"message": "session/read", "protocol": version.PROTOCOL, "session": interrupted_sid},
                version.PROTOCOL,
            )
            assert read_after["ok"] is True
            assert read_after["worktree"]["cleaned"] is True
        finally:
            rt2.stop(timeout=5)
    finally:
        if rt.accepting:
            rt.stop(timeout=5)


@pytest.mark.parametrize("snapshot_format", ["current", "earlier", "earlier_encoded_pins"])
def test_r2_journal_after_commit_pre_turn1_survival_request_key_and_tampered_rollback(
    tmp_path, monkeypatch, snapshot_format,
):
    from components.worktrees import journal

    srv, rt, p = _make_server(tmp_path, monkeypatch)
    repo = tmp_path / "repo"
    _init_repo(repo)
    try:
        # 1. Journal stays "creating" during SQLite write_row and becomes "active" after commit (#7).
        wt_svc = rt.services["worktrees"]
        seen_states = []
        orig_prepare = wt_svc.prepare_workspace

        def spy_prepare(*args, **kwargs):
            prepared = orig_prepare(*args, **kwargs)
            if prepared is None:
                return None
            orig_writer = prepared.row_writer
            orig_after = prepared.after_commit

            def wrapped_writer(db, sid):
                orig_writer(db, sid)
                entries = journal.read_entries(p.worktrees_journal)
                seen_states.append(
                    ("during_write", [e.get("state") for e in entries.values()])
                )

            def wrapped_after(sid, row_snapshot=None):
                orig_after(sid, row_snapshot)
                entries = journal.read_entries(p.worktrees_journal)
                seen_states.append(
                    ("after_commit", [e.get("state") for e in entries.values()])
                )

            return wt_service_mod.PreparedWorkspace(
                workspace=prepared.workspace,
                pins_patch=prepared.pins_patch,
                row_writer=wrapped_writer,
                after_commit=wrapped_after,
                rollback=prepared.rollback,
                reuse_session=prepared.reuse_session,
            )

        monkeypatch.setattr(wt_svc, "prepare_workspace", spy_prepare)
        start = srv.reply_to(
            "session/start",
            {
                "message": "session/start",
                "protocol": version.PROTOCOL,
                "id": "pre-turn1-start-1",
                "title": "pre-turn-1",
                "source": "cli",
                "workspace": str(repo),
                "worktree": True,
            },
            version.PROTOCOL,
        )
        monkeypatch.setattr(wt_svc, "prepare_workspace", orig_prepare)
        assert start["ok"] is True
        sid = start["session"]
        wt_path = Path(rt.store.session(sid)["workspace"])
        assert seen_states == [
            ("during_write", ["creating"]),
            ("after_commit", ["active"]),
        ]

        # 2. Replay after message_replies is cleared reuses the existing session via request_key (#7).
        rt.store.write(lambda db: db.execute("DELETE FROM message_replies"))
        replay = srv.reply_to(
            "session/start",
            {
                "message": "session/start",
                "protocol": version.PROTOCOL,
                "id": "pre-turn1-start-1",
                "title": "pre-turn-1",
                "source": "cli",
                "workspace": str(repo),
                "worktree": True,
            },
            version.PROTOCOL,
        )
        assert replay["ok"] is True
        assert replay["session"] == sid
        assert len(list(p.worktrees.iterdir())) == 1

        # 3. Pre-Turn-1 session (no .jsonl yet) survives deleting state.sqlite and rebooting (#7),
        # while a tampered "creating" entry pointing outside common_dir/worktrees/ is NOT deleted (#3).
        tampered_dir = p.worktrees / "tampered-not-ours"
        tampered_dir.mkdir(mode=0o700)
        (tampered_dir / "keep.txt").write_text("precious\n")
        (tampered_dir / ".git").write_text(f"gitdir: {tmp_path / 'elsewhere'}\n")
        journal.upsert_entry(
            p.worktrees_journal,
            "tampered-op-1",
            {
                "state": "creating",
                "session": None,
                "target_dir": str(tampered_dir),
                "repo_root": str(repo.resolve()),
                "common_dir": str((repo / ".git").resolve()),
                "branch": "feature/tampered",
                "created_branch": True,
                "source_head_sha": "0" * 40,
            },
        )

        rt.stop(timeout=5)
        if snapshot_format != "current":
            op_id, entry = journal.find_by_session(p.worktrees_journal, sid)
            snapshot = entry["session_row"]
            snapshot["network"] = "web"
            snapshot["switch"] = json.dumps({"network": "web"})
            pins = snapshot["pins"]
            if isinstance(pins, str):
                pins = json.loads(pins)
            pins["ceiling"] = {"network": "web"}
            snapshot["pins"] = json.dumps(pins) if snapshot_format == "earlier_encoded_pins" else pins
            journal.upsert_entry(p.worktrees_journal, op_id, entry)
            paths.format_file(p.home).write_text(json.dumps({**paths.home_formats(), "store_format": 13}))
            with closing(sqlite3.connect(p.db)) as db, db:
                db.execute("PRAGMA user_version = 13")
            backup = home_update.update(p.home)
            saved = journal.read_entries(backup / "state" / p.worktrees_journal.name)
            assert saved[op_id]["session_row"] == snapshot
            assert paths.check_home(p.home)
        for db_file in (p.state / "state.sqlite", p.state / "state.sqlite-wal", p.state / "state.sqlite-shm"):
            if db_file.exists():
                db_file.unlink()
        assert not (p.sessions / f"{sid}.jsonl").exists()

        srv2, rt2, _ = _make_server(tmp_path, monkeypatch)
        try:
            restored = rt2.store.session(sid)
            assert restored is not None
            assert restored["workspace"] == str(wt_path)
            assert restored["network"] == "on"
            if snapshot_format != "current":
                assert json.loads(restored["switch"]) == {"network": "on"}
                assert json.loads(restored["pins"])["ceiling"] == {"network": "on"}
            wt_row = rt2.services["worktrees"]._row(sid)
            assert wt_row is not None and wt_row["path"] == str(wt_path)
            # Tampered directory stayed untouched on disk and stayed in journal for inspection.
            assert (tampered_dir / "keep.txt").read_text() == "precious\n"
            assert "tampered-op-1" in journal.read_entries(p.worktrees_journal)
        finally:
            rt2.stop(timeout=5)
    finally:
        if rt.accepting:
            rt.stop(timeout=5)


def test_r2_cleanup_idle_child_path_sharing_workspace_change_jobs_and_no_deadlock(
    tmp_path, monkeypatch,
):
    import sys
    import time

    srv, rt, p = _make_server(tmp_path, monkeypatch)
    repo = tmp_path / "repo"
    _init_repo(repo)
    other_ws = tmp_path / "other-ws"
    other_ws.mkdir()
    try:
        # 1. Cleanup with an IDLE child subagent MUST succeed (no self-refusal, no self-deadlock) (#11).
        parent = srv.reply_to(
            "session/submit",
            {
                "message": "session/submit",
                "protocol": version.PROTOCOL,
                "id": "parent-idle-child",
                "text": "hello",
                "source": "cli",
                "workspace": str(repo),
                "worktree": True,
            },
            version.PROTOCOL,
        )
        assert parent["ok"] is True
        parent_sid = parent["session"]
        assert rt.wait(timeout=10)
        parent_wt = rt.store.session(parent_sid)["workspace"]

        parent_sess = rt.harness(parent_sid)
        child_sid, problem = rt.services["subagents"].start(
            parent_sid,
            parent_sess,
            "idle helper task",
            "fresh",
            "idle helper",
            1,
        )
        assert problem is None and child_sid is not None
        assert rt.wait(timeout=10)

        # Path-only session (no managed_worktree pin) sharing wt_path blocks cleanup while busy (#11).
        path_only = srv.reply_to(
            "session/start",
            {
                "message": "session/start",
                "protocol": version.PROTOCOL,
                "id": "path-only-start",
                "title": "path-only",
                "source": "cli",
                "workspace": parent_wt,
            },
            version.PROTOCOL,
        )
        assert path_only["ok"] is True
        path_only_sid = path_only["session"]

        po_state = rt.state(path_only_sid)
        with po_state.lock:
            rt.hold_runner(po_state, threading.current_thread())
        try:
            refused_po = srv.reply_to(
                "session/cleanup_worktree",
                {
                    "message": "session/cleanup_worktree",
                    "protocol": version.PROTOCOL,
                    "id": "clean-while-path-only-busy",
                    "session": parent_sid,
                },
                version.PROTOCOL,
            )
            assert refused_po["ok"] is False
            assert "running or waiting" in refused_po["error"]
        finally:
            with po_state.lock:
                rt.let_go(po_state, leaving=False)

        # Active background job on child blocks cleanup; once stopped, cleanup succeeds with idle child (#11).
        jobs_svc = rt.services["jobs"]
        proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        job_id = jobs_svc.start(child_sid, proc, "sleep 30")
        try:
            refused_job = srv.reply_to(
                "session/cleanup_worktree",
                {
                    "message": "session/cleanup_worktree",
                    "protocol": version.PROTOCOL,
                    "id": "clean-while-job-running",
                    "session": parent_sid,
                },
                version.PROTOCOL,
            )
            assert refused_job["ok"] is False
            assert "job" in refused_job["error"]
        finally:
            handles = jobs_svc.stop_session_work(child_sid, by="model")
            jobs_svc.wait_stopped_work(handles, time.monotonic() + 5)

        cleaned = srv.reply_to(
            "session/cleanup_worktree",
            {
                "message": "session/cleanup_worktree",
                "protocol": version.PROTOCOL,
                "id": "clean-with-idle-child",
                "session": parent_sid,
            },
            version.PROTOCOL,
        )
        assert cleaned["ok"] is True and cleaned["cleaned"] is True
        assert not Path(parent_wt).exists()

        # session/set(workspace=...) moving into or out of a cleaned worktree is refused (#11).
        move_out = srv.reply_to(
            "session/set",
            {
                "message": "session/set",
                "protocol": version.PROTOCOL,
                "id": "set-ws-out",
                "session": path_only_sid,
                "workspace": str(other_ws),
            },
            version.PROTOCOL,
        )
        assert move_out["ok"] is False
        assert "cleaned up" in move_out["error"]

        other_sess = srv.reply_to(
            "session/start",
            {
                "message": "session/start",
                "protocol": version.PROTOCOL,
                "id": "other-ws-start",
                "title": "other",
                "source": "cli",
                "workspace": str(other_ws),
            },
            version.PROTOCOL,
        )
        move_in = srv.reply_to(
            "session/set",
            {
                "message": "session/set",
                "protocol": version.PROTOCOL,
                "id": "set-ws-in",
                "session": other_sess["session"],
                "workspace": parent_wt,
            },
            version.PROTOCOL,
        )
        assert move_in["ok"] is False

        # Starting a new job on a cleaned worktree session is refused (#11).
        proc2 = subprocess.Popen(
            [sys.executable, "-c", "print('hi')"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        with pytest.raises(Exception, match="cleaned up"):
            jobs_svc.start(child_sid, proc2, "echo hi")

        # 2. Concurrent session/set(workspace) + session/submit + session/cleanup_worktree: zero deadlock (#11).
        race_start = srv.reply_to(
            "session/start",
            {
                "message": "session/start",
                "protocol": version.PROTOCOL,
                "id": "race-wt-start",
                "title": "race",
                "source": "cli",
                "workspace": str(repo),
                "worktree": True,
            },
            version.PROTOCOL,
        )
        race_sid = race_start["session"]
        race_wt = Path(rt.store.session(race_sid)["workspace"])
        race_sub = race_wt / "sub"
        race_sub.mkdir(exist_ok=True)
        barrier = threading.Barrier(3)
        replies = []

        def do_call(msg_type, payload):
            barrier.wait()
            replies.append(srv.reply_to(msg_type, payload, version.PROTOCOL))

        threads = [
            threading.Thread(
                target=do_call,
                args=(
                    "session/set",
                    {
                        "message": "session/set",
                        "protocol": version.PROTOCOL,
                        "id": "race-set",
                        "session": race_sid,
                        "workspace": str(race_sub),
                    },
                ),
            ),
            threading.Thread(
                target=do_call,
                args=(
                    "session/submit",
                    {
                        "message": "session/submit",
                        "protocol": version.PROTOCOL,
                        "id": "race-submit",
                        "session": race_sid,
                        "text": "ping",
                        "source": "cli",
                    },
                ),
            ),
            threading.Thread(
                target=do_call,
                args=(
                    "session/cleanup_worktree",
                    {
                        "message": "session/cleanup_worktree",
                        "protocol": version.PROTOCOL,
                        "id": "race-clean",
                        "session": race_sid,
                    },
                ),
            ),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
            assert not t.is_alive(), "concurrent set/submit/cleanup deadlocked"
        assert len(replies) == 3
        assert rt.wait(timeout=10)
    finally:
        rt.stop(timeout=5)


def test_r2_locked_worktree_revert_physical_completed_recovery_and_delete_guards(
    tmp_path, monkeypatch,
):
    from components.worktrees import journal

    srv, rt, p = _make_server(tmp_path, monkeypatch)
    repo = tmp_path / "repo"
    _init_repo(repo)
    try:
        # 1. Locked worktree refusal reverts journal back to "active" (#12).
        s1 = srv.reply_to(
            "session/submit",
            {
                "message": "session/submit",
                "protocol": version.PROTOCOL,
                "id": "locked-wt-1",
                "text": "hi",
                "source": "cli",
                "workspace": str(repo),
                "worktree": True,
            },
            version.PROTOCOL,
        )
        sid1 = s1["session"]
        assert rt.wait(timeout=10)
        wt1_path = rt.store.session(sid1)["workspace"]
        _git(repo, "worktree", "lock", wt1_path)

        locked_res = srv.reply_to(
            "session/cleanup_worktree",
            {
                "message": "session/cleanup_worktree",
                "protocol": version.PROTOCOL,
                "id": "clean-locked",
                "session": sid1,
            },
            version.PROTOCOL,
        )
        assert locked_res["ok"] is False
        op1, entry1 = journal.find_by_session(p.worktrees_journal, sid1)
        assert op1 is not None and entry1["state"] == "active"

        # 2. session/delete refuses dirty worktree AND refuses shared worktree (#13).
        _git(repo, "worktree", "unlock", wt1_path)
        (Path(wt1_path) / "app.txt").write_text("dirty\n")
        del_dirty = srv.reply_to(
            "session/delete",
            {
                "message": "session/delete",
                "protocol": version.PROTOCOL,
                "id": "del-dirty-1",
                "session": sid1,
            },
            version.PROTOCOL,
        )
        assert del_dirty["ok"] is False
        assert "uncommitted changes" in del_dirty["error"]
        (Path(wt1_path) / "app.txt").write_text("v1\n")

        forked = srv.reply_to(
            "session/fork",
            {
                "message": "session/fork",
                "protocol": version.PROTOCOL,
                "id": "fork-guard",
                "session": sid1,
            },
            version.PROTOCOL,
        )
        assert forked["ok"] is True
        del_shared = srv.reply_to(
            "session/delete",
            {
                "message": "session/delete",
                "protocol": version.PROTOCOL,
                "id": "del-shared-1",
                "session": sid1,
            },
            version.PROTOCOL,
        )
        assert del_shared["ok"] is False
        assert "share its managed worktree" in del_shared["error"]

        # 3. Boot recovery with physical_completed=True preserves measured counts & writes worktrees/cleaned (#12).
        s2 = srv.reply_to(
            "session/submit",
            {
                "message": "session/submit",
                "protocol": version.PROTOCOL,
                "id": "phys-complete-1",
                "text": "hi",
                "source": "cli",
                "workspace": str(repo),
                "worktree": True,
            },
            version.PROTOCOL,
        )
        sid2 = s2["session"]
        assert rt.wait(timeout=10)
        row2 = rt.services["worktrees"]._row(sid2)
        meta2 = wt_service_mod._row_to_managed(row2)
        _git(repo, "worktree", "remove", "--force", meta2.path)
        _git(repo, "branch", "-D", meta2.branch)
        op2, entry2 = journal.find_by_session(p.worktrees_journal, sid2)
        journal.upsert_entry(
            p.worktrees_journal,
            op2,
            {
                **entry2,
                "state": "cleaning",
                "session": sid2,
                "meta": meta2.to_dict(),
                "physical_started": True,
                "physical_completed": True,
                "branch_kept": True,
                "commits_ahead": 2,
                "cleaned_at": 1700000000.0,
            },
        )

        rt.stop(timeout=5)
        srv2, rt2, _ = _make_server(tmp_path, monkeypatch)
        try:
            read2 = srv2.reply_to(
                "session/read",
                {"message": "session/read", "protocol": version.PROTOCOL, "session": sid2},
                version.PROTOCOL,
            )
            assert read2["ok"] is True
            assert read2["worktree"]["cleaned"] is True
            assert read2["worktree"]["branch_kept"] is True
            assert read2["worktree"]["commits_ahead"] == 2
            # Verify worktrees/cleaned was appended to the session log so rebuild preserves it.
            log_text = (p.sessions / f"{sid2}.jsonl").read_text()
            assert "worktrees/cleaned" in log_text
            _, final_entry = journal.find_by_session(p.worktrees_journal, sid2)
            assert final_entry["state"] == "cleaned"
        finally:
            rt2.stop(timeout=5)
    finally:
        if rt.accepting:
            rt.stop(timeout=5)


def test_bucket_a_delete_resurrection_locked_delete_and_crash_correlation(tmp_path, monkeypatch):
    from components.worktrees import journal

    srv, rt, p = _make_server(tmp_path, monkeypatch)
    repo = tmp_path / "repo"
    _init_repo(repo)
    try:
        # 1. cleanup_worktree -> session/delete -> restart must NOT resurrect deleted session (#13a).
        s_del = srv.reply_to(
            "session/start",
            {
                "message": "session/start",
                "protocol": version.PROTOCOL,
                "id": "start-then-clean-del",
                "title": "ephemeral",
                "source": "cli",
                "workspace": str(repo),
                "worktree": True,
            },
            version.PROTOCOL,
        )
        assert s_del["ok"] is True
        del_sid = s_del["session"]
        clean_res = srv.reply_to(
            "session/cleanup_worktree",
            {
                "message": "session/cleanup_worktree",
                "protocol": version.PROTOCOL,
                "id": "clean-before-del",
                "session": del_sid,
            },
            version.PROTOCOL,
        )
        assert clean_res["ok"] is True and clean_res["cleaned"] is True
        del_res = srv.reply_to(
            "session/delete",
            {
                "message": "session/delete",
                "protocol": version.PROTOCOL,
                "id": "delete-after-clean",
                "session": del_sid,
            },
            version.PROTOCOL,
        )
        assert del_res["ok"] is True
        _, retired_entry = journal.find_by_session(p.worktrees_journal, del_sid)
        assert retired_entry is not None
        assert retired_entry.get("session_deleted") is True
        assert "session_row" not in retired_entry

        # 2. session/delete on a clean Git-locked checkout fails cleanly WITHOUT forgetting owner (#13a).
        s_lock = srv.reply_to(
            "session/start",
            {
                "message": "session/start",
                "protocol": version.PROTOCOL,
                "id": "start-locked-del",
                "title": "locked-owner",
                "source": "cli",
                "workspace": str(repo),
                "worktree": True,
            },
            version.PROTOCOL,
        )
        assert s_lock["ok"] is True
        lock_sid = s_lock["session"]
        lock_wt = rt.store.session(lock_sid)["workspace"]
        _git(repo, "worktree", "lock", lock_wt)
        try:
            del_locked = srv.reply_to(
                "session/delete",
                {
                    "message": "session/delete",
                    "protocol": version.PROTOCOL,
                    "id": "del-locked-1",
                    "session": lock_sid,
                },
                version.PROTOCOL,
            )
            assert del_locked["ok"] is False
            assert rt.store.session(lock_sid) is not None
            assert Path(lock_wt).is_dir()
        finally:
            _git(repo, "worktree", "unlock", lock_wt)

        # 3. Simulated crash between SQLite commit and after_commit correlates by target_dir (#7a).
        s_crash = srv.reply_to(
            "session/start",
            {
                "message": "session/start",
                "protocol": version.PROTOCOL,
                "id": "start-crash-window",
                "title": "crash-window",
                "source": "cli",
                "workspace": str(repo),
                "worktree": True,
            },
            version.PROTOCOL,
        )
        assert s_crash["ok"] is True
        crash_sid = s_crash["session"]
        crash_wt = rt.store.session(crash_sid)["workspace"]
        crash_op, crash_entry = journal.find_by_session(p.worktrees_journal, crash_sid)
        # Rewind journal back to pre-after_commit state: state="creating", session=None.
        journal.upsert_entry(
            p.worktrees_journal,
            crash_op,
            {
                **{k: v for k, v in crash_entry.items() if k != "session_row"},
                "state": "creating",
                "session": None,
                "target_dir": crash_wt,
            },
        )

        # 4. Boot "creating" entry with branch_created_confirmed=False and no checkout/admin evidence
        # preserves an existing free named branch (#9).
        _git(repo, "branch", "feature/unconfirmed-keep")
        journal.upsert_entry(
            p.worktrees_journal,
            "ambiguous-creating-1",
            {
                "state": "creating",
                "session": None,
                "target_dir": str(p.worktrees / "never-created-dir"),
                "repo_root": str(repo.resolve()),
                "common_dir": str((repo / ".git").resolve()),
                "branch": "feature/unconfirmed-keep",
                "created_branch": True,
                "branch_created_confirmed": False,
                "source_head_sha": _git(repo, "rev-parse", "HEAD").stdout.strip(),
            },
        )

        rt.stop(timeout=5)
        srv2, rt2, _ = _make_server(tmp_path, monkeypatch)
        try:
            # Deleted session did NOT resurrect (#13a).
            assert rt2.store.session(del_sid) is None
            # Crash-window committed worktree survived and transitioned to "active" (#7a).
            assert rt2.store.session(crash_sid) is not None
            assert Path(crash_wt).is_dir()
            _, healed = journal.find_by_session(p.worktrees_journal, crash_sid)
            assert healed is not None and healed["state"] == "active"
            # Unconfirmed branch was preserved (#9).
            branches = _git(
                repo, "for-each-ref", "--format=%(refname:short)", "refs/heads"
            ).stdout.splitlines()
            assert "feature/unconfirmed-keep" in branches
        finally:
            rt2.stop(timeout=5)
    finally:
        if rt.accepting:
            rt.stop(timeout=5)


def test_bucket_a_request_digest_cleaning_replay_new_submit_notices_retired_and_torn_tail(
    tmp_path, monkeypatch,
):
    from components.worktrees import journal

    srv, rt, p = _make_server(tmp_path, monkeypatch)
    repo = tmp_path / "repo"
    _init_repo(repo)
    try:
        # 1. Replay during "cleaning" reuses session; mismatched content with same id is refused (#7b).
        s1 = srv.reply_to(
            "session/submit",
            {
                "message": "session/submit",
                "protocol": version.PROTOCOL,
                "id": "digest-msg-1",
                "text": "initial task",
                "source": "cli",
                "workspace": str(repo),
                "worktree": True,
            },
            version.PROTOCOL,
        )
        assert s1["ok"] is True
        sid1 = s1["session"]
        assert rt.wait(timeout=10)
        wt1_path = rt.store.session(sid1)["workspace"]

        # Simulate message_replies cleared while journal is in "cleaning" state.
        rt.store.write(lambda db: db.execute("DELETE FROM message_replies"))
        rt.store.write(lambda db: db.execute("DELETE FROM inbox"))
        op1, entry1 = journal.find_by_session(p.worktrees_journal, sid1)
        journal.upsert_entry(p.worktrees_journal, op1, {**entry1, "state": "cleaning"})

        same_replay = srv.reply_to(
            "session/submit",
            {
                "message": "session/submit",
                "protocol": version.PROTOCOL,
                "id": "digest-msg-1",
                "text": "initial task",
                "source": "cli",
                "workspace": str(repo),
                "worktree": True,
            },
            version.PROTOCOL,
        )
        assert same_replay["ok"] is True
        assert same_replay["session"] == sid1

        mismatch_replay = srv.reply_to(
            "session/submit",
            {
                "message": "session/submit",
                "protocol": version.PROTOCOL,
                "id": "digest-msg-1",
                "text": "DIFFERENT PAYLOAD",
                "source": "cli",
                "workspace": str(repo),
                "worktree": True,
            },
            version.PROTOCOL,
        )
        assert mismatch_replay["ok"] is False
        assert "different request" in mismatch_replay["error"]
        journal.upsert_entry(p.worktrees_journal, op1, entry1)

        # 2. Subagent message notice AND new-session submit are refused on cleaning/cleaned wt (#11).
        parent_sess = rt.harness(sid1)
        child_sid, problem = rt.services["subagents"].start(
            sid1,
            parent_sess,
            "helper task",
            "fresh",
            "helper",
            1,
        )
        assert problem is None and child_sid is not None
        assert rt.wait(timeout=10)

        wt_svc = rt.services["worktrees"]
        with wt_svc._reservation_lock:
            wt_svc._cleaning_paths.add(wt1_path)
        try:
            notice_res = rt.services["subagents"].send(child_sid, sid1, "late notice")
            assert notice_res.startswith("Not sent:")
            assert not rt.store.has_queued(sid1)

            new_sub = srv.reply_to(
                "session/submit",
                {
                    "message": "session/submit",
                    "protocol": version.PROTOCOL,
                    "id": "new-submit-into-cleaning",
                    "text": "sneak in",
                    "source": "cli",
                    "workspace": wt1_path,
                },
                version.PROTOCOL,
            )
            assert new_sub["ok"] is False
            assert "cleaned up" in new_sub["error"]
        finally:
            with wt_svc._reservation_lock:
                wt_svc._cleaning_paths.discard(wt1_path)

        # 3. If log.append fails AFTER physical removal, wt_path stays blocked via _retired_paths (#12).
        orig_log_fn = rt.log

        def fail_append_log(sid_arg, lock_arg):
            real_log = orig_log_fn(sid_arg, lock_arg)

            def boom_append(_entry):
                raise OSError("simulated disk full during log append")

            monkeypatch.setattr(real_log, "append", boom_append)
            return real_log

        monkeypatch.setattr(rt, "log", fail_append_log)
        try:
            failed_clean = srv.reply_to(
                "session/cleanup_worktree",
                {
                    "message": "session/cleanup_worktree",
                    "protocol": version.PROTOCOL,
                    "id": "clean-log-append-fail",
                    "session": sid1,
                },
                version.PROTOCOL,
            )
            assert failed_clean["ok"] is False
        finally:
            monkeypatch.setattr(rt, "log", orig_log_fn)

        assert not Path(wt1_path).exists()
        # wt1_path remains blocked from new admissions via _retired_paths even though DB cleaned_at is None.
        blocked_after = srv.reply_to(
            "session/submit",
            {
                "message": "session/submit",
                "protocol": version.PROTOCOL,
                "id": "admit-after-physical-fail",
                "session": sid1,
                "text": "blocked",
                "source": "cli",
            },
            version.PROTOCOL,
        )
        assert blocked_after["ok"] is False
        assert "cleaned up" in blocked_after["error"]

        # 4. Append a torn final line to sid1's log and restart: boot recovery repairs tail,
        # appends worktrees/cleaned, verifies it is present, and transitions cleaning -> cleaned (#12).
        log_path = p.sessions / f"{sid1}.jsonl"
        with open(log_path, "ab") as stream:
            stream.write(b'{"seq": 999, "broken": ')
        rt.stop(timeout=5)

        srv2, rt2, _ = _make_server(tmp_path, monkeypatch)
        try:
            read_healed = srv2.reply_to(
                "session/read",
                {"message": "session/read", "protocol": version.PROTOCOL, "session": sid1},
                version.PROTOCOL,
            )
            assert read_healed["ok"] is True
            assert read_healed["worktree"]["cleaned"] is True
            assert "worktrees/cleaned" in log_path.read_text()
            _, healed_entry = journal.find_by_session(p.worktrees_journal, sid1)
            assert healed_entry["state"] == "cleaned"
        finally:
            rt2.stop(timeout=5)
    finally:
        if rt.accepting:
            rt.stop(timeout=5)


def test_bucket_a_fast_guards_zero_git_on_non_git_and_zero_disk_io_under_state_lock(
    tmp_path, monkeypatch,
):
    from components.worktrees import git_state as gs_mod

    srv, rt, p = _make_server(tmp_path, monkeypatch)
    plain = tmp_path / "plain-non-git"
    plain.mkdir()
    try:
        # 1. Zero git subprocesses on non-Git workspace for both turn_end and session/read.
        def forbid_git(*args, **kwargs):
            raise AssertionError("git subprocess must not run on non-Git workspaces")

        monkeypatch.setattr(gs_mod.subprocess, "run", forbid_git)
        sub = srv.reply_to(
            "session/submit",
            {
                "message": "session/submit",
                "protocol": version.PROTOCOL,
                "id": "non-git-turn-1",
                "text": "hello plain",
                "source": "cli",
                "workspace": str(plain),
            },
            version.PROTOCOL,
        )
        assert sub["ok"] is True
        sid = sub["session"]
        assert rt.wait(timeout=10)
        read = srv.reply_to(
            "session/read",
            {"message": "session/read", "protocol": version.PROTOCOL, "session": sid},
            version.PROTOCOL,
        )
        assert read["ok"] is True
        assert read["git_state"] is None

        # 2. Normal non-worktree submit performs zero disk/realpath I/O in worktrees.refuse_admit under state.lock.
        def forbid_canonical(*args, **kwargs):
            raise AssertionError("refuse_admit must not touch disk on normal non-worktree submit")

        monkeypatch.setattr(wt_service_mod, "_canonical_path", forbid_canonical)
        sub2 = srv.reply_to(
            "session/submit",
            {
                "message": "session/submit",
                "protocol": version.PROTOCOL,
                "id": "non-git-turn-2",
                "session": sid,
                "text": "second turn",
                "source": "cli",
            },
            version.PROTOCOL,
        )
        assert sub2["ok"] is True
        assert rt.wait(timeout=10)
    finally:
        rt.stop(timeout=5)


def test_concurrent_session_delete_and_project_remove_zero_deadlock(tmp_path, monkeypatch):
    import time

    srv, rt, p = _make_server(tmp_path, monkeypatch)
    repo = tmp_path / "repo"
    _init_repo(repo)
    try:
        added = srv.reply_to(
            "project/add",
            {
                "message": "project/add",
                "protocol": version.PROTOCOL,
                "id": "proj-add-del-race",
                "root": str(repo),
                "name": "race-proj",
            },
            version.PROTOCOL,
        )
        assert added["ok"] is True
        pid = added["project"]["project_id"]

        sub = srv.reply_to(
            "session/submit",
            {
                "message": "session/submit",
                "protocol": version.PROTOCOL,
                "id": "wt-proj-submit",
                "text": "hello",
                "source": "cli",
                "project_id": pid,
                "worktree": True,
            },
            version.PROTOCOL,
        )
        assert sub["ok"] is True
        sid = sub["session"]
        assert rt.wait(timeout=10)

        barrier = threading.Barrier(2)
        results = {}

        def do_delete():
            barrier.wait()
            results["delete"] = srv.reply_to(
                "session/delete",
                {
                    "message": "session/delete",
                    "protocol": version.PROTOCOL,
                    "id": "del-race-1",
                    "session": sid,
                },
                version.PROTOCOL,
            )

        def do_remove():
            barrier.wait()
            results["remove"] = srv.reply_to(
                "project/remove",
                {
                    "message": "project/remove",
                    "protocol": version.PROTOCOL,
                    "id": "rm-race-1",
                    "project_id": pid,
                },
                version.PROTOCOL,
            )

        started = time.monotonic()
        t_del = threading.Thread(target=do_delete)
        t_rm = threading.Thread(target=do_remove)
        t_del.start()
        t_rm.start()
        t_del.join(timeout=8)
        t_rm.join(timeout=8)
        elapsed = time.monotonic() - started

        assert not t_del.is_alive() and not t_rm.is_alive(), "session/delete + project/remove deadlocked"
        assert elapsed < 5.0, f"concurrent delete/remove stalled ({elapsed:.2f}s)"
        assert results["delete"]["ok"] is True
        assert results["remove"]["ok"] is True
    finally:
        rt.stop(timeout=5)
