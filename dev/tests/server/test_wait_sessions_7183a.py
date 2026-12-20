"""Comprehensive tests for Z.E.R.O. 7.18.3a: 0-thread `session/wait_sessions`,
crash/restart recovery, `Timeline` parity, and `session/list` state/limit filters.
"""

import json
import socket
import subprocess
import threading
import time
from pathlib import Path

import pytest

import assembly
from client.connection import (
    Connection, NotRunning, ProtocolError, WaitDisconnected, request as wire_request,
)
from client.local import ClientPaths
from client.timeline import Timeline, _find_turn_receipt
from core import attribution, entries
from core.asking import PARK
from dev.tests.server.test_runtime import ScriptedModel
from protocol import version
from server import server as server_mod
from server.main import build_runtime
from server.server import Server
from server.wait_sessions import ParkedWaiter, WaitRegistry
from server.watchers import WatcherHub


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


def _write_skill(ws, name, body):
    folder = ws / ".agents" / "skills" / name
    folder.mkdir(parents=True, exist_ok=True)
    if not (ws / ".git").exists():
        (ws / ".git").mkdir(exist_ok=True)
    text = (
        f"---\nname: {name}\ndescription: Skill {name} description.\n---\n\n{body}\n"
    )
    (folder / "SKILL.md").write_text(text, encoding="utf-8")


class BlockingModel(ScriptedModel):
    """ScriptedModel that signals `entered` and waits on `release` before replying."""

    def __init__(self, entered, release, answer="done", *, script=None, gates=None):
        super().__init__(script if script is not None else [{"content": answer}])
        self.gates = list(gates) if gates is not None else [(entered, release)]

    def take(self, api, model, shown, options, kind, stream):
        if self.gates:
            ent, rel = self.gates.pop(0)
            if ent is not None:
                ent.set()
            if rel is not None:
                rel.wait(timeout=15.0)
        return super().take(api, model, shown, options, kind, stream)


def _build_runtime_for(paths, models, *, default_model="scripted"):
    models_toml = paths.home / "models.toml"
    if models_toml.is_file():
        models_toml.write_text(
            models_toml.read_text(encoding="utf-8").replace("32768", "128000"),
            encoding="utf-8",
        )
    default = ScriptedModel([{"content": "ok"}])

    def make_session(sid, info, log=None, ask=PARK):
        chosen = (
            models.get(sid)
            or models.get(info.get("title"))
            or models.get("default")
            or default
        )
        return assembly.server_session(
            paths,
            sid,
            info,
            log=log,
            ask=ask,
            client=chosen,
            instructions=None,
            workspace=Path(info["workspace"]),
            workspace_writes=True,
            limits={"model_retry_seconds": 0},
        )

    return build_runtime(paths, make_session, model=default_model)


def _start_server(
    paths, models, *, server_idle_minutes=None, default_model="scripted", before_serve=None,
):
    runtime = _build_runtime_for(paths, models, default_model=default_model)
    srv = Server(runtime, paths, server_idle_minutes=server_idle_minutes)
    if before_serve is not None:
        before_serve(srv, runtime)
    ready = threading.Event()
    thread = threading.Thread(target=srv.serve, args=(ready,), daemon=True)
    thread.start()
    assert ready.wait(timeout=10.0)
    return srv, runtime, thread


def _raw_send_wait(sock_path, payload):
    conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    conn.settimeout(10.0)
    conn.connect(str(sock_path))
    conn.sendall((json.dumps(payload) + "\n").encode("utf-8"))
    return conn


def _read_reply(conn, timeout=10.0):
    conn.settimeout(timeout)
    with conn.makefile(encoding="utf-8") as stream:
        line = stream.readline()
    return json.loads(line) if line else None


def _wait_until(predicate, timeout=5.0, interval=0.02):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


def test_wait_sessions_zero_threads_per_parked_waiter_and_eof_cleanup(paths, tmp_path):
    """50 concurrent parked `session/wait_sessions` clients add <= 1 OS thread total,
    reap immediately on client EOF, and wake all remaining waiters on turn settlement."""
    ws = tmp_path / "ws_zero_threads"
    ws.mkdir()
    entered = threading.Event()
    release = threading.Event()
    srv, _runtime, thread = _start_server(
        paths,
        {"default": BlockingModel(entered, release, answer="all settled")},
    )
    try:
        client = Timeline(paths=paths, auto_start=False)
        started = client.submit(
            "run slow turn",
            workspace=str(ws),
            mode="workspace",
            wait=False,
        )
        sid = started["session_id"]
        assert entered.wait(timeout=5.0)

        # Warm baseline before parking 50 concurrent waiters.
        baseline_threads = threading.active_count()
        sockets = []
        req = {
            "message": "session/wait_sessions",
            "protocol": version.PROTOCOL,
            "sessions": [{"session_id": sid, "after_seq": 0}],
            "wait_for": "turn_settled",
            "timeout_seconds": 30,
        }
        for _ in range(50):
            sockets.append(_raw_send_wait(paths.socket, req))

        assert _wait_until(
            lambda: len(srv.wait_registry._waiters) == 50 and srv.connections == 50,
            timeout=5.0,
        )
        # Allow short-lived handler threads to finish exiting after detaching.
        assert _wait_until(
            lambda: threading.active_count() <= baseline_threads + 1,
            timeout=5.0,
        ), f"thread leak: baseline={baseline_threads}, now={threading.active_count()}"

        # Close 25 clients while parked; selector EOF must reap them immediately.
        for conn in sockets[:25]:
            conn.close()
        assert _wait_until(
            lambda: len(srv.wait_registry._waiters) == 25 and srv.connections == 25,
            timeout=5.0,
        )

        # Release the running turn and verify all 25 remaining clients wake cleanly.
        release.set()
        for conn in sockets[25:]:
            try:
                reply = _read_reply(conn, timeout=10.0)
                assert reply is not None
                assert reply["ok"] is True
                assert reply["timed_out"] is False
                assert len(reply["ready"]) == 1
                item = reply["ready"][0]
                assert item["session_id"] == sid
                assert item["status"] == "answered"
                assert item["reply"]["answer"] == "all settled"
                assert item["seq"] > 0
            finally:
                conn.close()

        assert _wait_until(
            lambda: len(srv.wait_registry._waiters) == 0 and srv.connections == 0,
            timeout=5.0,
        )
    finally:
        release.set()
        srv.stop()
        thread.join(timeout=5.0)


def test_wait_sessions_light_watch_allows_server_idle_exit(paths, tmp_path):
    """A parked `session/wait_sessions` with `keeps_server_up=False` does not block
    server idle exit and receives `bye: 'idle'` cleanly."""
    ws = tmp_path / "ws_idle"
    ws.mkdir()
    srv, _runtime, thread = _start_server(
        paths,
        {"default": ScriptedModel([{"content": "ok"}])},
        server_idle_minutes=0.004,
    )
    try:
        conn = Connection(paths, source="zero_client")
        sid = conn.start("Idle wait", mode="workspace", workspace=str(ws))["session"]
        sock = _raw_send_wait(
            paths.socket,
            {
                "message": "session/wait_sessions",
                "protocol": version.PROTOCOL,
                "sessions": [{"session_id": sid, "after_seq": 0}],
                "wait_for": "turn_settled",
                "timeout_seconds": 30,
                "keeps_server_up": False,
            },
        )
        try:
            assert _wait_until(
                lambda: len(srv.wait_registry._waiters) == 1 and srv.holding() == 0,
                timeout=3.0,
            )
            reply = _read_reply(sock, timeout=10.0)
            assert reply is not None
            assert reply["ok"] is False
            assert reply["bye"] == "idle"
        finally:
            sock.close()
        thread.join(timeout=5.0)
        assert not thread.is_alive()
    finally:
        srv.stop()
        thread.join(timeout=5.0)


def test_wait_sessions_wakeup_semantics_and_protocol_refusal(paths, tmp_path):
    """Covers Protocol <= 12 refusal, pre-park validation, caller vs human user wake,
    any_event, multi-session wake, blocked_on_approval, waiting_for_approval, and delete."""
    ws = tmp_path / "ws_semantics"
    ws.mkdir()
    entered = threading.Event()
    release = threading.Event()
    entered2 = threading.Event()
    release2 = threading.Event()
    slow_model = BlockingModel(
        entered,
        release,
        script=[
            {"tools": [("run_command", {"command": "echo step1"})]},
            {"content": "slow finished"},
        ],
        gates=[(entered, release), (entered2, release2)],
    )
    fast_model = ScriptedModel([{"content": "fast finished"}])
    ask_model = ScriptedModel([
        {"tools": [("run_command", {"command": "echo hi", "outside_sandbox": True})]},
        {"content": "after approval"},
    ])
    srv, runtime, thread = _start_server(
        paths,
        {
            "Slow": slow_model,
            "Fast": fast_model,
            "AskReturn": ask_model,
            "AskPark": ScriptedModel([
                {"tools": [("run_command", {"command": "echo hi", "outside_sandbox": True})]},
                {"content": "approved"},
            ]),
        },
    )
    try:
        # 1. Protocol <= 12 refusal on session/wait_sessions and session/list state/limit.
        s_v12 = _raw_send_wait(
            paths.socket,
            {
                "message": "session/wait_sessions",
                "protocol": 12,
                "sessions": [{"session_id": "any"}],
            },
        )
        try:
            r_v12 = _read_reply(s_v12)
            assert r_v12["ok"] is False
            assert r_v12["error"] == "this server reads protocols 15 to 15, not 12"
        finally:
            s_v12.close()

        s_list_v12 = _raw_send_wait(
            paths.socket,
            {
                "message": "session/list",
                "protocol": 12,
                "state": "idle",
            },
        )
        try:
            r_list_v12 = _read_reply(s_list_v12)
            assert r_list_v12["ok"] is False
            assert r_list_v12["error"] == "this server reads protocols 15 to 15, not 12"
        finally:
            s_list_v12.close()

        # 2. Pre-park validation rejects unknown session, empty list, negative after_seq.
        caller = Connection(paths, source="zero_client")
        with pytest.raises(ProtocolError, match="no session"):
            caller.wait_sessions([{"session_id": "nonexistent-sid"}])
        with pytest.raises(ProtocolError):
            caller.reply_to({
                "message": "session/wait_sessions",
                "sessions": [],
            })
            caller.call({
                "message": "session/wait_sessions",
                "sessions": [],
            })
        assert len(srv.wait_registry._waiters) == 0

        # 3. Caller prompt on running session does NOT falsely wake wait_for="turn_settled".
        slow_sid = caller.start("Slow", mode="workspace", workspace=str(ws))["session"]
        caller.send("start slow work", session=slow_sid)
        assert entered.wait(timeout=5.0)
        timed = caller.wait_sessions(
            [{"session_id": slow_sid, "after_seq": 0}],
            wait_for="turn_settled",
            timeout_seconds=0.1,
        )
        assert timed["timed_out"] is True
        assert timed["ready"] == []

        # 4. wait_for="any_event" sees the caller's prompt record immediately.
        any_ev = caller.wait_sessions(
            [{"session_id": slow_sid, "after_seq": 0}],
            wait_for="any_event",
            timeout_seconds=1.0,
        )
        assert any_ev["timed_out"] is False
        assert any_ev["ready"][0]["session_id"] == slow_sid
        assert any_ev["ready"][0]["status"] == "running"
        assert len(any_ev["ready"][0]["events"]) >= 1
        seq_after_caller = any_ev["ready"][0]["seq"]

        # 5. Human user jump-in wakes wait_for="turn_settled" immediately while running!
        wait_result = {}

        def _park_for_user_jump():
            wait_result["reply"] = caller.wait_sessions(
                [{"session_id": slow_sid, "after_seq": seq_after_caller}],
                wait_for="turn_settled",
                timeout_seconds=10.0,
            )

        wait_thread = threading.Thread(target=_park_for_user_jump, daemon=True)
        wait_thread.start()
        assert _wait_until(lambda: len(srv.wait_registry._waiters) == 1, timeout=3.0)

        human = Connection(paths, source="web")
        human.send("Hold on, switch to port 8090", session=slow_sid, when_busy="steer")
        # Release step 1 so the turn ingests the human steer before blocking in step 2.
        release.set()
        assert entered2.wait(timeout=5.0)
        wait_thread.join(timeout=5.0)
        assert not wait_thread.is_alive()
        reply_user = wait_result["reply"]
        assert reply_user["timed_out"] is False
        assert reply_user["ready"][0]["status"] == "running"
        assert reply_user["ready"][0]["last_actor"]["kind"] == "user"
        assert any(
            "8090" in json.dumps(ev) for ev in reply_user["ready"][0]["events"]
        )

        # 6. Multi-session wait: fast session wakes immediately while slow is still running.
        fast_sid = caller.start("Fast", mode="workspace", workspace=str(ws))["session"]
        multi_result = {}

        def _park_multi():
            multi_result["reply"] = caller.wait_sessions(
                [
                    {"session_id": slow_sid, "after_seq": reply_user["ready"][0]["seq"]},
                    {"session_id": fast_sid, "after_seq": 0},
                ],
                wait_for="turn_settled",
                timeout_seconds=10.0,
            )

        multi_thread = threading.Thread(target=_park_multi, daemon=True)
        multi_thread.start()
        assert _wait_until(lambda: len(srv.wait_registry._waiters) == 1, timeout=3.0)
        caller.send("quick task", session=fast_sid)
        multi_thread.join(timeout=5.0)
        assert not multi_thread.is_alive()
        assert multi_result["reply"]["timed_out"] is False
        assert multi_result["reply"]["ready"][0]["session_id"] == fast_sid
        assert multi_result["reply"]["ready"][0]["status"] == "answered"
        assert multi_result["reply"]["ready"][0]["reply"]["answer"] == "fast finished"

        # Finish slow session step 2.
        release2.set()
        settled_slow = caller.wait_sessions(
            [{"session_id": slow_sid, "after_seq": reply_user["ready"][0]["seq"]}],
            wait_for="turn_settled",
            timeout_seconds=10.0,
        )
        assert settled_slow["timed_out"] is False
        assert settled_slow["ready"][0]["status"] == "answered"
        assert settled_slow["ready"][0]["reply"]["answer"] == "slow finished"

        # 7. ask_policy="return_to_caller" -> status="blocked_on_approval" + pending_ask.
        ask_ret_sid = caller.start(
            "AskReturn",
            mode="workspace",
            workspace=str(ws),
            ask_policy="return_to_caller",
        )["session"]
        caller.send("run outside", session=ask_ret_sid)
        blocked = caller.wait_sessions(
            [{"session_id": ask_ret_sid, "after_seq": 0}],
            wait_for="turn_settled",
            timeout_seconds=10.0,
        )
        assert blocked["timed_out"] is False
        assert blocked["ready"][0]["status"] == "blocked_on_approval"
        assert blocked["ready"][0]["pending_ask"] is not None

        # 8. ask_policy="park_for_user" -> status="waiting_for_approval" + pending_ask.
        ask_park_sid = caller.start(
            "AskPark",
            mode="workspace",
            workspace=str(ws),
            ask_policy="park_for_user",
        )["session"]
        caller.send("run outside parked", session=ask_park_sid)
        parked_ask = caller.wait_sessions(
            [{"session_id": ask_park_sid, "after_seq": 0}],
            wait_for="turn_settled",
            timeout_seconds=10.0,
        )
        assert parked_ask["timed_out"] is False
        assert parked_ask["ready"][0]["status"] == "waiting_for_approval"
        assert parked_ask["ready"][0]["pending_ask"] is not None

        # 9. Session deletion wakes parked waiter with status="deleted".
        del_sid = caller.start("ToDelete", mode="workspace", workspace=str(ws))["session"]
        caller.send("seed log before delete", session=del_sid)
        seeded = caller.wait_sessions(
            [{"session_id": del_sid, "after_seq": 0}],
            wait_for="turn_settled",
            timeout_seconds=10.0,
        )
        del_after = seeded["ready"][0]["seq"]
        del_result = {}

        def _park_delete():
            del_result["reply"] = caller.wait_sessions(
                [{"session_id": del_sid, "after_seq": del_after}],
                wait_for="turn_settled",
                timeout_seconds=10.0,
            )

        del_thread = threading.Thread(target=_park_delete, daemon=True)
        del_thread.start()
        assert _wait_until(lambda: len(srv.wait_registry._waiters) == 1, timeout=3.0)
        caller.delete(del_sid)
        del_thread.join(timeout=5.0)
        assert not del_thread.is_alive()
        assert del_result["reply"]["timed_out"] is False
        assert del_result["reply"]["ready"][0]["session_id"] == del_sid
        assert del_result["reply"]["ready"][0]["status"] == "deleted"
    finally:
        release.set()
        release2.set()
        srv.stop()
        thread.join(timeout=5.0)


def test_wait_sessions_survives_server_restart_without_missed_transitions(
    paths, tmp_path, monkeypatch,
):
    """With nonzero after_seq (Turn 1 settled at seq=N, Turn 2 admitted/pending),
    stopping Server 1 BEFORE Turn 2 settles and booting Server 2 on the same ZERO_HOME
    causes Timeline.wait(after_seq=N) to reconnect to Server 2 and return Turn 2."""
    ws = tmp_path / "ws_restart"
    ws.mkdir()
    srv1, rt1, thread1 = _start_server(
        paths,
        {"default": ScriptedModel([{"content": "turn 1 done"}])},
    )
    srv2 = None
    thread2 = None
    try:
        client = Timeline(paths=paths, auto_start=False)
        t1 = client.submit(
            "first turn",
            workspace=str(ws),
            mode="workspace",
            wait=True,
        )
        sid = t1["session_id"]
        after_turn1 = t1["seq"]
        assert after_turn1 > 0
        assert t1["reply"]["answer"] == "turn 1 done"

        # Pause dispatch on Server 1 so Turn 2 is durably admitted in SQLite
        # but cannot settle on Server 1 before restart.
        monkeypatch.setattr(rt1, "dispatch", lambda *_a, **_kw: None)
        started2 = client.submit(
            "second turn across restart",
            session_id=sid,
            wait=False,
        )
        assert started2["status"] == "running"
        assert started2["seq"] == after_turn1

        wait_box = {}

        def _wait_across_restart():
            wait_box["result"] = client.wait(
                [{"session_id": sid, "after_seq": after_turn1}],
                wait_for="turn_settled",
                timeout_seconds=15.0,
            )

        waiter_thread = threading.Thread(target=_wait_across_restart, daemon=True)
        waiter_thread.start()
        assert _wait_until(lambda: len(srv1.wait_registry._waiters) == 1, timeout=5.0)

        # Stop Server 1 while Turn 2 is still unsettled and the waiter is parked.
        srv1.stop("restart")
        thread1.join(timeout=10.0)
        assert not thread1.is_alive()

        # Boot a brand-new Server 2 on the exact same ZERO_HOME to run Turn 2,
        # capturing the actual session/wait_sessions wire request it receives.
        srv2_wait_requests = []

        def _hook_srv2(server_obj, _rt):
            orig_wait = server_obj.wait_sessions

            def _capture_wait(conn, request, protocol):
                srv2_wait_requests.append(dict(request))
                return orig_wait(conn, request, protocol)

            server_obj.wait_sessions = _capture_wait

        srv2, _rt2, thread2 = _start_server(
            paths,
            {"default": ScriptedModel([{"content": "turn 2 resumed on server 2"}])},
            before_serve=_hook_srv2,
        )
        assert srv2 is not srv1
        assert srv2.started >= srv1.started

        waiter_thread.join(timeout=10.0)
        assert not waiter_thread.is_alive()
        assert len(srv2_wait_requests) >= 1
        assert srv2_wait_requests[0]["sessions"] == [
            {"session_id": sid, "after_seq": after_turn1},
        ]
        assert srv2_wait_requests[0].get("allow_missing") is True
        res = wait_box["result"]
        assert res["timed_out"] is False
        assert len(res["ready"]) == 1
        item = res["ready"][0]
        assert item["session_id"] == sid
        assert item["status"] == "answered"
        assert item["seq"] > after_turn1
        assert item["reply"]["answer"] == "turn 2 resumed on server 2"
        assert item["events"]
        assert all(ev["seq"] > after_turn1 for ev in item["events"])
    finally:
        srv1.stop()
        thread1.join(timeout=5.0)
        if srv2 is not None:
            srv2.stop()
        if thread2 is not None:
            thread2.join(timeout=5.0)


def test_conversation_timeline(paths, tmp_path):
    """End-to-end parity test for `client.timeline.Timeline` across
    submit, wait_sessions, edit, read, and projects."""
    repo = tmp_path / "repo_parity"
    _init_git_repo(repo)
    _write_skill(repo, "tdd-demo", "Write failing tests first.")
    _git(repo, "add", ".agents/skills/tdd-demo/SKILL.md")
    _git(repo, "commit", "-m", "add tdd-demo skill")

    entered = threading.Event()
    release = threading.Event()
    srv, _runtime, thread = _start_server(
        paths,
        {
            "default": ScriptedModel([
                {"content": "first reply"},
                {"content": "second reply"},
                {"content": "forked reply"},
                {"content": "stopped turn"},
            ]),
            "SlowStop": BlockingModel(entered, release, answer="never"),
        },
    )
    try:
        client = Timeline(paths=paths, auto_start=False)

        # 1. projects: add -> list -> rename -> verify -> remove later.
        added = client.projects("add", root=str(repo), name="Demo Repo")["project"]
        pid = added["project_id"]
        assert added["name"] == "Demo Repo"
        listed = client.projects("list")["projects"]
        assert any(p["project_id"] == pid for p in listed)
        renamed = client.projects("rename", project_id=pid, name="Renamed Repo")["project"]
        assert renamed["name"] == "Renamed Repo"

        # 2. submit(wait=True, worktree=True, skills, project_id, request_id).
        r1 = client.submit(
            "build feature",
            workspace=str(repo),
            project_id=pid,
            worktree=True,
            skills=["tdd-demo"],
            ask_policy="return_to_caller",
            mode="workspace",
            network="on",
            request_id="req-create-1",
            wait=True,
        )
        sid = r1["session_id"]
        assert r1["project_id"] == pid
        assert r1["status"] == "answered"
        assert r1["seq"] > 0
        assert r1["reply"]["answer"] == "first reply"
        assert r1["effective_pins"]["worktree"] is not None
        assert r1["effective_pins"]["skills"] == ["tdd-demo"]
        assert r1["effective_pins"]["ask_policy"] == "return_to_caller"
        assert r1["git_state"] is not None
        assert r1["git_state"]["branch"].startswith("zero/")
        assert r1["usage"] is not None

        # 3. Idempotent request_id replay returns receipt without duplicating turns.
        r1_replay = client.submit(
            "build feature",
            workspace=str(repo),
            project_id=pid,
            worktree=True,
            skills=["tdd-demo"],
            ask_policy="return_to_caller",
            mode="workspace",
            network="on",
            request_id="req-create-1",
            wait=True,
        )
        assert r1_replay["session_id"] == sid
        assert r1_replay["seq"] == r1["seq"]
        assert r1_replay["status"] == "answered"

        # 4. expected_seq optimistic concurrency -> status="seq_advanced" with 0 state change.
        r2 = client.submit(
            "follow up",
            session_id=sid,
            expected_seq=r1["seq"],
            wait=True,
        )
        assert r2["status"] == "answered"
        assert r2["seq"] > r1["seq"]

        stale = client.submit(
            "stale steer",
            session_id=sid,
            expected_seq=r1["seq"],
            wait=True,
        )
        assert stale["status"] == "seq_advanced"
        assert stale["seq"] == r2["seq"]
        assert len(stale["events"]) >= 1

        # 5. fork_session_id + fork_seq branching.
        forked = client.submit(
            "continue from fork",
            fork_session_id=sid,
            fork_seq=r1["seq"],
            wait=True,
        )
        assert forked["session_id"] != sid
        assert forked["status"] == "answered"

        # 6. Fail closed on unavailable model.
        with pytest.raises(ProtocolError):
            client.submit(
                "strict fail",
                workspace=str(repo),
                model="nonexistent_server/no_such_model",
                wait=True,
            )

        # 7. edit: update, cleanup_worktree, and stop.
        upd = client.edit(
            sid,
            "update",
            mode="readOnly",
            network="off",
            subagents=False,
            ask_policy="park_for_user",
        )
        assert upd["effective_pins"]["mode"] == "readOnly"
        assert upd["effective_pins"]["network"] == "off"
        assert upd["effective_pins"]["subagents"] is False
        assert upd["effective_pins"]["ask_policy"] == "park_for_user"

        cleaned = client.edit(
            sid, "cleanup_worktree", keep_branch=False, force=True,
        )
        assert cleaned["cleaned"] is True
        assert cleaned["branch_kept"] is False

        stop_sid = client.connection.start(
            "SlowStop", mode="workspace", workspace=str(repo),
        )["session"]
        client.connection.send("run forever", session=stop_sid)
        assert entered.wait(timeout=5.0)
        stopped = client.edit(stop_sid, "stop")
        assert stopped["stopped"] is True
        release.set()

        # 8. read: detail and filtered list (project_id, state, limit).
        detail = client.read(sid, after_seq=0, limit=50)
        assert detail["session_id"] == sid
        assert detail["project_id"] == pid
        assert detail["status"] == "answered"
        assert detail["effective_pins"]["mode"] == "readOnly"
        assert len(detail["events"]) >= 2

        listed_proj = client.read(project_id=pid, state="idle", limit=1)
        assert len(listed_proj["sessions"]) == 1
        assert listed_proj["sessions"][0]["project_id"] == pid

        # 9. projects: remove.
        removed = client.projects("remove", project_id=pid)
        assert removed["removed"] == pid
    finally:
        release.set()
        srv.stop()
        thread.join(timeout=5.0)


def test_wait_registry_slow_reader_does_not_stall_other_waiters_and_o1_park():
    """R1 #1 & #5: Slow/unread socket buffers asynchronously via EVENT_WRITE without
    blocking fast waiters; parking N waiters evaluates only the newly added waiter (O(1))."""
    eval_calls = []
    ready_sids = set()

    def evaluate(entries_list, wait_for):
        eval_calls.append(entries_list)
        out = []
        for sid, _ in entries_list:
            if sid in ready_sids:
                out.append({"session_id": sid, "status": "answered", "seq": 1})
        return out

    def encode_reply(reply, protocol):
        if reply.get("ready") and reply["ready"][0]["session_id"] == "slow":
            # Large payload forces partial non-blocking write on tiny SO_SNDBUF.
            return (json.dumps({**reply, "pad": "x" * 2_000_000}) + "\n").encode()
        return (json.dumps(reply) + "\n").encode()

    reg = WaitRegistry(evaluate, encode_reply, write_timeout_seconds=0.25)
    sockets_to_close = []
    done_counts = {"slow": 0, "fast": 0, "parked": 0}
    try:
        # 1. Verify O(1) evaluation on park(): parking 20 waiters on one sid invokes
        # evaluate ~20 times total, not O(N^2) = 210.
        for _ in range(20):
            s_srv, s_cli = socket.socketpair()
            sockets_to_close.append(s_cli)
            ok, _ = reg.park(ParkedWaiter(
                conn=s_srv, protocol=version.PROTOCOL,
                entries=(("same-sid", 0),), wait_for="turn_settled",
                deadline=time.monotonic() + 30.0,
                on_done=lambda: done_counts.__setitem__("parked", done_counts["parked"] + 1),
            ))
            assert ok is True
        assert _wait_until(lambda: len(reg._waiters) == 20, timeout=3.0)
        assert len(eval_calls) <= 25, f"expected O(N) evals, got {len(eval_calls)}"

        # 2. Park a slow reader (never reads) and force a huge buffered write.
        slow_srv, slow_cli = socket.socketpair()
        sockets_to_close.append(slow_cli)
        try:
            slow_srv.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
            slow_cli.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        except OSError:
            pass
        ok, _ = reg.park(ParkedWaiter(
            conn=slow_srv, protocol=version.PROTOCOL,
            entries=(("slow", 0),), wait_for="turn_settled",
            deadline=time.monotonic() + 30.0,
            on_done=lambda: done_counts.__setitem__("slow", done_counts["slow"] + 1),
        ))
        assert ok is True
        ready_sids.add("slow")
        reg.notify(("slow",))

        # 3. Park a fast waiter while slow writer is pending; fast waiter must finish immediately.
        fast_srv, fast_cli = socket.socketpair()
        sockets_to_close.append(fast_cli)
        ready_sids.add("fast")
        t0 = time.monotonic()
        ok, _ = reg.park(ParkedWaiter(
            conn=fast_srv, protocol=version.PROTOCOL,
            entries=(("fast", 0),), wait_for="turn_settled",
            deadline=time.monotonic() + 30.0,
            on_done=lambda: done_counts.__setitem__("fast", done_counts["fast"] + 1),
        ))
        assert ok is True
        fast_reply = _read_reply(fast_cli, timeout=2.0)
        elapsed = time.monotonic() - t0
        assert fast_reply["ok"] is True
        assert fast_reply["ready"][0]["session_id"] == "fast"
        assert elapsed < 0.5
        assert done_counts["fast"] == 1

        # Slow writer times out independently and invokes on_done once.
        assert _wait_until(lambda: done_counts["slow"] == 1, timeout=2.0)
    finally:
        reg.close("stopped")
        assert done_counts["parked"] == 20
        for sock in sockets_to_close:
            try:
                sock.close()
            except OSError:
                pass


def test_watcher_hub_token_removal_and_light_watches_rollback(paths, tmp_path, monkeypatch):
    """R1 #2: WatcherHub removes bound-method listeners cleanly via opaque token,
    and Server rolls back light_watches if wait_registry.park() raises."""
    hub = WatcherHub()
    seen = []

    class Sink:
        def on_notify(self, sids):
            seen.append(set(sids))

    sink = Sink()
    token = hub.add_wait_listener(sink.on_notify)
    hub.notify_list_changed(("s1",))
    assert seen == [{"s1"}]
    hub.remove_wait_listener(token)
    hub.notify_list_changed(("s2",))
    assert seen == [{"s1"}]

    ws = tmp_path / "ws_rollback"
    ws.mkdir()
    srv, _rt, thread = _start_server(paths, {"default": ScriptedModel([{"content": "ok"}])})
    try:
        conn = Connection(paths, source="zero_client")
        sid = conn.start("Rollback", mode="workspace", workspace=str(ws))["session"]

        def broken_park(waiter):
            raise OSError("simulated socketpair failure")

        monkeypatch.setattr(srv.wait_registry, "park", broken_park)
        reply = conn.reply_to({
            "message": "session/wait_sessions",
            "sessions": [{"session_id": sid, "after_seq": 0}],
            "keeps_server_up": False,
        })
        assert reply["ok"] is False
        assert _wait_until(lambda: srv.connections == 0 and srv.light_watches == 0, timeout=3.0)
    finally:
        srv.stop()
        thread.join(timeout=5.0)


def test_wait_sessions_human_jump_in_after_completed_turn_never_returns_stale_reply(
    paths, tmp_path,
):
    """R1 #3: When Turn 1 settled and Turn 2 is running with a human steer,
    wait_sessions reports status='running' and reply=None (never Turn 1's reply)."""
    ws = tmp_path / "ws_stale_reply"
    ws.mkdir()
    ent2a = threading.Event()
    rel2a = threading.Event()
    ent2b = threading.Event()
    rel2b = threading.Event()
    srv, _rt, thread = _start_server(
        paths,
        {
            "default": BlockingModel(
                None,
                None,
                script=[
                    {"content": "turn 1 answer"},
                    {"tools": [("run_command", {"command": "echo step1"})]},
                    {"content": "turn 2 answer"},
                ],
                gates=[(None, None), (ent2a, rel2a), (ent2b, rel2b)],
            )
        },
    )
    try:
        client = Timeline(paths=paths, auto_start=False)
        r1 = client.submit("first", workspace=str(ws), mode="workspace", wait=True)
        sid = r1["session_id"]
        assert r1["reply"]["answer"] == "turn 1 answer"

        started2 = client.submit("second", session_id=sid, wait=False)
        assert ent2a.wait(timeout=5.0)

        human = Connection(paths, source="web")
        human.send("human steer mid-turn-2", session=sid, when_busy="steer")
        rel2a.set()
        assert ent2b.wait(timeout=5.0)

        waited = client.wait(
            [{"session_id": sid, "after_seq": started2["seq"]}],
            wait_for="turn_settled",
            timeout_seconds=5.0,
        )
        assert waited["timed_out"] is False
        item = waited["ready"][0]
        assert item["status"] == "running"
        assert item["reply"] is None
        assert item["last_actor"]["kind"] == "user"
        assert any("human steer mid-turn-2" in json.dumps(ev) for ev in item["events"])
    finally:
        rel2a.set()
        rel2b.set()
        srv.stop()
        thread.join(timeout=5.0)


def test_wait_sessions_private_record_damaged_log_and_allow_missing(paths, tmp_path):
    """R1 #4: Private durable records wake any_event, damaged logs fail immediately
    instead of timing out, and allow_missing=True handles deleted sessions on reconnect."""
    ws = tmp_path / "ws_r1_4"
    ws.mkdir()
    srv, runtime, thread = _start_server(
        paths,
        {"default": ScriptedModel([{"content": "ok"}, {"content": "ok2"}])},
    )
    try:
        client = Timeline(paths=paths, auto_start=False)
        r1 = client.submit("seed", workspace=str(ws), mode="workspace", wait=True)
        sid = r1["session_id"]
        seq_before = r1["seq"]

        # 1. Append a private durable record (not exposed in public wire events).
        priv_entry = entries.Entry(
            type="model/provider_item",
            id="priv-rec-1",
            origin="model",
            fields={"route": "scripted", "kind": "opaque", "item": {}},
        )
        rec = runtime.append_side_record(sid, priv_entry)
        assert rec.seq > seq_before
        ev = client.wait(
            [{"session_id": sid, "after_seq": seq_before}],
            wait_for="any_event",
            timeout_seconds=1.0,
        )
        assert ev["timed_out"] is False
        assert ev["ready"][0]["seq"] >= rec.seq
        assert ev["ready"][0]["events"] == []

        # 2. Corrupt log -> wait_sessions returns terminal status='failed' immediately.
        r2 = client.submit("corrupt me", workspace=str(ws), mode="workspace", wait=True)
        bad_sid = r2["session_id"]
        log_path = paths.sessions / f"{bad_sid}.jsonl"
        log_path.write_text("{not valid json\n", encoding="utf-8")
        # Clear cached harness if any so read_branch parses disk log.
        if bad_sid in runtime.states:
            runtime.states[bad_sid].clear_harness()
        damaged = client.wait(
            [{"session_id": bad_sid, "after_seq": r2["seq"]}],
            wait_for="turn_settled",
            timeout_seconds=1.0,
        )
        assert damaged["timed_out"] is False
        assert damaged["ready"][0]["status"] == "failed"

        # 3. allow_missing=False refuses missing sid; allow_missing=True returns deleted.
        with pytest.raises(ProtocolError, match="no session"):
            client.wait([{"session_id": "gone-session", "after_seq": 0}])
        res_missing = client.wait(
            [
                {"session_id": "gone-session", "after_seq": 3},
                {"session_id": sid, "after_seq": rec.seq},
            ],
            timeout_seconds=1.0,
            allow_missing=True,
        )
        assert res_missing["timed_out"] is False
        assert res_missing["ready"][0]["session_id"] == "gone-session"
        assert res_missing["ready"][0]["status"] == "deleted"
    finally:
        srv.stop()
        thread.join(timeout=5.0)


def test_submit_no_wait_request_id_replay_and_continuation_pins(paths, tmp_path):
    """R1 #6, #7, #9, #10, #11: wait=False never skips fast completions, request_id replay
    returns exact Turn 1 receipt after Turn 2 ran, new sessions default ask_policy to
    return_to_caller, continuation pins apply via session/set, and read stays exact."""
    ws = tmp_path / "ws_r1_client"
    ws.mkdir()
    srv, _runtime, thread = _start_server(
        paths,
        {
            "default": ScriptedModel([
                {"content": "turn one"},
                {"content": "turn two"},
                {"content": "fast no-wait"},
                {"content": "after retune"},
            ])
        },
    )
    try:
        client = Timeline(paths=paths, auto_start=False)

        # R1 #9: new session defaults ask_policy to return_to_caller.
        t1 = client.submit(
            "first",
            workspace=str(ws),
            mode="workspace",
            request_id="req-exact-1",
            wait=None,
        )
        sid = t1["session_id"]
        assert t1["status"] == "answered"
        assert t1["reply"]["answer"] == "turn one"
        assert t1["effective_pins"]["ask_policy"] == "return_to_caller"

        # Run Turn 2, then replay Turn 1's request_id -> must return Turn 1's exact receipt!
        t2 = client.submit(
            "second",
            session_id=sid,
            request_id="req-exact-2",
            wait=True,
        )
        assert t2["reply"]["answer"] == "turn two"
        assert t2["seq"] > t1["seq"]

        t1_replay = client.submit(
            "first",
            workspace=str(ws),
            mode="workspace",
            request_id="req-exact-1",
            wait=True,
        )
        assert t1_replay["session_id"] == sid
        assert t1_replay["seq"] == t1["seq"]
        assert t1_replay["reply"]["answer"] == "turn one"

        # R1 #6: submit(wait=False) never returns post-turn seq with status='running'.
        nw = client.submit("fast", session_id=sid, wait=False)
        if nw["status"] == "answered":
            assert nw["reply"]["answer"] == "fast no-wait"
        else:
            assert nw["status"] == "running"
            waited = client.wait(
                [{"session_id": sid, "after_seq": nw["seq"]}],
                timeout_seconds=5.0,
            )
            assert waited["timed_out"] is False
            assert waited["ready"][0]["reply"]["answer"] == "fast no-wait"

        # R1 #9: create-only options rejected on existing session; continuation pins applied.
        with pytest.raises(ValueError, match="worktree"):
            client.submit("bad", session_id=sid, worktree=True)
        with pytest.raises(ProtocolError):
            client.submit(
                "strict fail",
                session_id=sid,
                model="no_such_server/no_such_model",
            )
        t4 = client.submit(
            "after retune",
            session_id=sid,
            mode="readOnly",
            network="off",
            wait=True,
        )
        assert t4["status"] == "answered"
        assert t4["effective_pins"]["mode"] == "readOnly"
        assert t4["effective_pins"]["network"] == "off"

        # R1 #10: read validates limit 1..500 and reports true tail seq & status on empty page.
        with pytest.raises(ValueError, match="limit"):
            client.read(sid, limit=0)
        with pytest.raises(ValueError, match="limit"):
            client.read(sid, limit=501)
        tail_detail = client.read(sid, after_seq=99999, limit=10)
        assert tail_detail["events"] == []
        assert tail_detail["seq"] == t4["seq"]
        assert tail_detail["status"] == "answered"
        assert tail_detail["reply"]["answer"] == "after retune"

        # R1 #11: timeout_seconds=None on wait_sessions & negative timeout rejected pre-admission.
        w_none = client.wait([{"session_id": sid, "after_seq": 0}], timeout_seconds=None)
        assert w_none["timed_out"] is False
        with pytest.raises(ValueError, match="timeout_seconds"):
            client.submit("bad timeout", session_id=sid, timeout_seconds=-5)
    finally:
        srv.stop()
        thread.join(timeout=5.0)


def test_connection_truncated_eof_backoff_and_client_paths(tmp_path, monkeypatch):
    """R1 #8 & #12: Truncated EOF raises NotRunning, wait_sessions applies bounded backoff
    even when ensure() succeeds, and ClientPaths resolves relative home & preserves custody dir."""
    # 1. Truncated-line EOF -> NotRunning (not ProtocolError).
    sock_path = tmp_path / "trunc.sock"
    srv_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv_sock.bind(str(sock_path))
    srv_sock.listen(1)

    def _serve_truncated():
        conn, _ = srv_sock.accept()
        with conn:
            conn.recv(4096)
            conn.sendall(b'{"ok": tr')

    t = threading.Thread(target=_serve_truncated, daemon=True)
    t.start()
    try:
        with pytest.raises(NotRunning):
            wire_request(sock_path, {"message": "server/hello"}, timeout=2.0)
    finally:
        t.join(timeout=2.0)
        srv_sock.close()

    # 2. Bounded backoff prevents tight spin on repeated WaitDisconnected when ensure() succeeds.
    calls = {"wait": 0, "ensure": 0}

    class FakeConn:
        def __init__(self):
            self.paths = ClientPaths(tmp_path / "h")
            self.checked = True

        def ensure(self):
            calls["ensure"] += 1

        def wait_sessions(self, sessions, **kwargs):
            calls["wait"] += 1
            raise WaitDisconnected("restart", "restarting")

    client = Timeline(connection=FakeConn())
    with pytest.raises(WaitDisconnected):
        client.wait([{"session_id": "s1", "after_seq": 0}], timeout_seconds=0.25)
    assert 1 <= calls["wait"] <= 6
    assert calls["ensure"] >= 1

    # 3. ClientPaths resolves relative home and preserves ZERO_CUSTODY_DIR for default home.
    rel_dir = tmp_path / "rel_home"
    rel_dir.mkdir()
    custody = tmp_path / "custody_dir"
    custody.mkdir()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ZERO_HOME", "rel_home")
    monkeypatch.setenv("ZERO_CUSTODY_DIR", str(custody))
    p = ClientPaths("rel_home")
    assert p.home == rel_dir.resolve()
    env = p.environment()
    assert env["ZERO_HOME"] == str(rel_dir.resolve())
    assert env["ZERO_CUSTODY_DIR"] == str(custody.resolve())


def test_watch_list_state_limit_and_git_state_error_and_cleanup_source(paths, tmp_path):
    """R1 #10, #13, #15: watch_list maintains top-limit filtered window across diffs,
    wait_session_snapshot preserves git_state_error, and cleanup_worktree scopes caller source."""
    repo = tmp_path / "repo_r1"
    _init_git_repo(repo)
    srv, runtime, thread = _start_server(
        paths,
        {"default": ScriptedModel([{"content": "ok"}, {"content": "ok2"}])},
    )
    try:
        conn_a = Connection(paths, source="caller_a")
        conn_b = Connection(paths, source="caller_b")
        s1 = conn_a.start("S1", mode="workspace", workspace=str(repo))["session"]
        time.sleep(0.02)
        s2 = conn_a.start("S2", mode="workspace", workspace=str(repo))["session"]
        time.sleep(0.02)
        s3 = conn_a.start("S3", mode="workspace", workspace=str(repo))["session"]

        # R1 #13: watch_list with state="idle" and limit=1 emits upsert+remove when top row drops.
        with conn_a.watch_list(archived=False, state="idle", limit=1) as stream:
            first = next(iter(stream))
            assert len(first["sessions"]) == 1
            initial_top = first["sessions"][0]["id"]
            conn_a.archive(initial_top, archived=True)
            diff = next(iter(stream))
            assert len(diff.get("upsert", ())) == 1
            assert diff["upsert"][0]["id"] != initial_top
            assert initial_top in diff.get("remove", ())

        # R1 #10: turn_end with git_state_error preserves git_state=None (not overwritten by probe).
        client = Timeline(paths=paths, auto_start=False)
        r = client.submit("work", workspace=str(repo), mode="workspace", wait=True)
        sid = r["session_id"]
        err_end = entries.Entry(
            type="sessions/turn_end",
            id="turn-end-git-err-1",
            origin="system",
            fields={
                "outcome": "answered",
                "answer": "done with git error",
                "git_state": None,
                "git_state_error": "simulated git failure",
            },
        )
        runtime.append_side_record(sid, err_end)
        is_ready, snap = runtime.wait_session_snapshot(sid, after_seq=0, wait_for="turn_settled")
        assert is_ready is True
        assert snap["git_state"] is None
        assert snap["git_state_error"] == "simulated git failure"

        # R1 #15: cleanup_worktree stamps distinct source per caller for idempotency isolation.
        wt_a = conn_a.start("WtA", mode="workspace", workspace=str(repo), worktree=True)["session"]
        wt_b = conn_b.start("WtB", mode="workspace", workspace=str(repo), worktree=True)["session"]
        c_a = conn_a.cleanup_worktree(wt_a, keep_branch=False, force=True, request_id="same-id")
        c_b = conn_b.cleanup_worktree(wt_b, keep_branch=False, force=True, request_id="same-id")
        assert c_a["session"] == wt_a and c_a["cleaned"] is True
        assert c_b["session"] == wt_b and c_b["cleaned"] is True
    finally:
        srv.stop()
        thread.join(timeout=5.0)


def test_r2_1_teardown_settled_status_torn_snapshot_and_client_cursor_guard(
    paths, tmp_path, monkeypatch,
):
    """R2 #1: wait_session_snapshot reports settled terminal status during runner teardown,
    never emits a torn snapshot (re-notifying instead), and submit never advances past turn_end."""
    ws = tmp_path / "ws_r2_1"
    ws.mkdir()
    srv, runtime, thread = _start_server(
        paths,
        {"default": ScriptedModel([{"content": "settled before teardown"}])},
    )
    try:
        client = Timeline(paths=paths, source="cli", auto_start=False)
        r1 = client.submit("go", workspace=str(ws), mode="workspace", wait=True)
        sid = r1["session_id"]
        assert r1["status"] == "answered"
        assert r1["reply"]["answer"] == "settled before teardown"

        # 1. Simulate runner still clearing during teardown right after turn_end was written.
        # Both turn_settled (woken by human user message) and any_event MUST report settled
        # status="answered" + reply, NEVER status="running" at turn_end.seq.
        state = runtime.state(sid)
        with state.lock:
            state.runner = object()
        try:
            for wf in ("turn_settled", "any_event"):
                is_ready, snap = runtime.wait_session_snapshot(
                    sid, after_seq=0, wait_for=wf,
                )
                assert is_ready is True
                assert snap["status"] == "answered"
                assert snap["reply"]["answer"] == "settled before teardown"
                assert snap["seq"] == r1["seq"]
        finally:
            with state.lock:
                state.runner = None

        # 2. Torn snapshot after retry exhaustion returns (False, None) and re-notifies waiters.
        notified = []
        monkeypatch.setattr(
            runtime,
            "_read_consistent_wait_state",
            lambda _sid: (False, None, False, False, None, None, None),
        )
        monkeypatch.setattr(
            runtime.watcher_hub,
            "_notify_waiters",
            lambda sids: notified.append(tuple(sids)),
        )
        is_ready_torn, snap_torn = runtime.wait_session_snapshot(
            sid, after_seq=0, wait_for="turn_settled",
        )
        assert is_ready_torn is False
        assert snap_torn is None
        assert (sid,) in notified
    finally:
        srv.stop()
        thread.join(timeout=5.0)

    # 3. Client submit breaks and returns the turn_end receipt even if status is "running".
    class StubConn:
        source = "zero_client"
        actor = None
        ensure = None
        checked = True

        def __init__(self):
            self.paths = ClientPaths(tmp_path / "stub_r2_1")
            self.wait_calls = 0

        def send(self, _prompt, **_kw):
            return {"ok": True, "session": "s-stub", "id": "msg-1", "admitted": True}

        def read(self, _sid, **_kw):
            return {
                "ok": True, "project_id": None, "tail_seq": 3, "status": "answered",
                "effective_pins": {"mode": "workspace"}, "git_state": None,
                "usage": None, "pending_ask": None, "records": [],
            }

        def wait_sessions(self, sessions, **_kw):
            self.wait_calls += 1
            return {
                "ok": True,
                "timed_out": False,
                "ready": [{
                    "session_id": "s-stub",
                    "status": "running",
                    "seq": 3,
                    "events": [{
                        "seq": 3,
                        "entry": {
                            "type": "sessions/turn_end",
                            "fields": {
                                "inbox": "msg-1",
                                "actor": {"kind": "caller", "id": "zero_client", "label": "zero_client"},
                                "outcome": "answered",
                                "answer": "caught turn end",
                            },
                        },
                    }],
                }],
            }

    stub_conn = StubConn()
    stub_client = Timeline(connection=stub_conn)
    res = stub_client.submit("hi", wait=True, timeout_seconds=5.0)
    assert stub_conn.wait_calls == 1
    assert res["status"] == "answered"
    assert res["seq"] == 3
    assert res["reply"]["answer"] == "caught turn end"


def test_r2_2_wait_registry_thread_start_failure_rolls_back(monkeypatch):
    """R2 #2: Failed thread.start() cleans up selector/socketpair and leaves WaitRegistry safe."""
    from server.wait_sessions import ParkedWaiter, WaitRegistry

    registry = WaitRegistry(
        lambda *_a, **_kw: (False, None),
        lambda reply, _proto: json.dumps(reply).encode("utf-8") + b"\n",
    )

    def _boom(_self):
        raise RuntimeError("cannot start thread")

    monkeypatch.setattr(threading.Thread, "start", _boom)
    left, right = socket.socketpair()
    try:
        waiter = ParkedWaiter(
            conn=left,
            protocol=version.PROTOCOL,
            entries=(("s1", 0),),
            wait_for="turn_settled",
            deadline=time.monotonic() + 10.0,
            on_done=lambda: None,
        )
        with pytest.raises(RuntimeError, match="cannot start thread"):
            registry.park(waiter)
        assert registry._thread is None
        assert registry._selector is None
        assert registry._wake_r is None
        assert registry._wake_w is None
        assert len(registry._waiters) == 0
        # Calling close() after a failed start must succeed without RuntimeError.
        registry.close("shutdown")
    finally:
        left.close()
        right.close()


def test_r2_3_4_allow_missing_startup_deadline_utf8_eof_and_socket_timeout(
    tmp_path, monkeypatch,
):
    """R2 #3 & #4: Pre-validation disconnects keep allow_missing=False while post-bye/chunk
    retries set allow_missing=True; startup shares the single deadline; mid-UTF-8 EOF raises
    NotRunning; socket timeout stays tightly bounded."""
    # 1. Mid-UTF-8 multibyte truncated EOF raises NotRunning (not UnicodeDecodeError).
    sock_path = tmp_path / "utf8_trunc.sock"
    srv_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv_sock.bind(str(sock_path))
    srv_sock.listen(1)

    def _serve_mid_utf8():
        conn, _ = srv_sock.accept()
        with conn:
            conn.recv(4096)
            # First two bytes of 3-byte UTF-8 sequence for U+2014 (em-dash), no newline.
            conn.sendall(b'{"ok":true,"text":"\xe2\x80')

    t = threading.Thread(target=_serve_mid_utf8, daemon=True)
    t.start()
    try:
        with pytest.raises(NotRunning):
            wire_request(sock_path, {"message": "server/hello"}, timeout=2.0)
    finally:
        t.join(timeout=2.0)
        srv_sock.close()

    # 2. Pre-validation NotRunning keeps allow_missing=False; WaitDisconnected flips it True.
    seen_allow_missing = []

    class FlakyConn:
        def __init__(self):
            self.paths = ClientPaths(tmp_path / "flaky")
            self.checked = True
            self.calls = 0

        def ready(self):
            pass

        def ensure(self):
            pass

        def wait_sessions(self, sessions, *, allow_missing=False, **_kw):
            self.calls += 1
            seen_allow_missing.append(allow_missing)
            if self.calls == 1:
                raise NotRunning("pre-validation drop")
            if self.calls == 2:
                raise WaitDisconnected("restart", "restarting")
            return {"ok": True, "timed_out": False, "ready": []}

    flaky_client = Timeline(connection=FlakyConn())
    flaky_client.wait(["s1"], timeout_seconds=5.0)
    assert seen_allow_missing == [False, False, True]

    # 3. Startup-inclusive single deadline: slow ensure() reduces wire timeout (never adds fresh).
    observed_wire_timeouts = []

    class SlowStartConn:
        def __init__(self, sleep_sec):
            self.paths = ClientPaths(tmp_path / "slow_start")
            self.checked = False
            self._sleep = sleep_sec

        def ready(self):
            if not self.checked:
                time.sleep(self._sleep)
                self.checked = True

        def ensure(self):
            self.ready()

        def wait_sessions(self, sessions, *, timeout_seconds=0, **_kw):
            observed_wire_timeouts.append(timeout_seconds)
            return {"ok": True, "timed_out": True, "ready": []}

    slow_client = Timeline(connection=SlowStartConn(0.2))
    slow_client.wait(["s1"], timeout_seconds=0.35)
    assert len(observed_wire_timeouts) == 1
    assert 0.0 <= observed_wire_timeouts[0] <= 0.22

    observed_wire_timeouts.clear()
    exhausted_client = Timeline(connection=SlowStartConn(0.2))
    exhausted_res = exhausted_client.wait(["s1"], timeout_seconds=0.1)
    assert exhausted_res == {"timed_out": True, "ready": []}
    assert observed_wire_timeouts == []

    # 4. Tightened socket timeout on Connection.wait_sessions (1s wait <= 1.5s, not 6s).
    captured_sock_timeouts = []

    def _fake_reply_to(self, payload, timeout=None, **_kw):
        captured_sock_timeouts.append(timeout)
        return {"ok": True, "timed_out": True, "ready": []}

    monkeypatch.setattr(Connection, "reply_to", _fake_reply_to)
    conn = Connection(ClientPaths(tmp_path / "sock_t"))
    conn.wait_sessions([{"session_id": "s1", "after_seq": 0}], timeout_seconds=1.0)
    assert len(captured_sock_timeouts) == 1
    assert 1.0 < captured_sock_timeouts[0] <= 1.5


def test_r2_5_6_7_8_9_replay_atomic_pins_single_read_timeout_and_symlink_home(
    paths, tmp_path,
):
    """R2 #5-#9: No-wait replay, dual-caller isolation, historical replay pins, atomic
    continuation pins with expected_seq/model, single-snapshot read + limit=None,
    non-persisted submit(timeout_seconds), and symlink-preserving ClientPaths."""
    ws = tmp_path / "ws_r2_bundle"
    ws.mkdir()
    srv, _runtime, thread = _start_server(
        paths,
        {
            "default": ScriptedModel([
                {"content": "agent A answer"},
                {"content": "agent B answer"},
                {"content": "turn 2 after retune"},
                {"content": "atomic cont answer"},
            ]),
        },
    )
    try:
        actor_a = {"kind": "caller", "id": "agent-a", "label": "Agent A"}
        actor_b = {"kind": "caller", "id": "agent-b", "label": "Agent B"}
        client_a = Timeline(paths=paths, actor=actor_a, auto_start=False)
        client_b = Timeline(paths=paths, actor=actor_b, auto_start=False)

        # R2 #8: submit(timeout_seconds=...) is wait-only and never persists as session pin.
        t1_a = client_a.submit(
            "turn 1 by A",
            workspace=str(ws),
            mode="workspace",
            effort="low",
            timeout_seconds=15.0,
            request_id="shared-req-1",
            wait=True,
        )
        sid = t1_a["session_id"]
        assert t1_a["status"] == "answered"
        assert t1_a["reply"]["answer"] == "agent A answer"
        assert t1_a["effective_pins"]["timeout_seconds"] is None
        assert t1_a["effective_pins"]["mode"] == "workspace"
        assert t1_a["effective_pins"]["thinking_effort"] == "low"

        # R2 #5b: Caller B reuses the exact same request_id on the same session cleanly.
        t1_b = client_b.submit(
            "turn 1 by B",
            session_id=sid,
            request_id="shared-req-1",
            wait=True,
        )
        assert t1_b["status"] == "answered"
        assert t1_b["reply"]["answer"] == "agent B answer"

        # R2 #6: Atomic continuation pins via session/submit (zero session/set!).
        sent_messages = []
        orig_call = client_a.connection.call

        def _spy_call(payload, timeout=None):
            sent_messages.append(payload.get("message"))
            return orig_call(payload, timeout=timeout)

        client_a.connection.call = _spy_call
        try:
            # Stale expected_seq with pin overrides -> seq_advanced with 0 state change!
            stale = client_a.submit(
                "stale retune",
                session_id=sid,
                mode="readOnly",
                ask_policy="park_for_user",
                expected_seq=0,
                wait=True,
            )
            assert stale["status"] == "seq_advanced"
            assert "session/set" not in sent_messages
            after_stale = client_a.read(sid)
            assert after_stale["effective_pins"]["mode"] == "workspace"
            assert after_stale["effective_pins"]["ask_policy"] == "return_to_caller"

            # Invalid model on continuation fails closed with 0 state change!
            with pytest.raises(ProtocolError):
                client_a.submit(
                    "bad strict",
                    session_id=sid,
                    model="nonexistent/model",
                    wait=True,
                )
            assert client_a.read(sid)["effective_pins"]["model"] == after_stale["effective_pins"]["model"]

            # Valid continuation pin override applies atomically in one session/submit!
            sent_messages.clear()
            t2 = client_a.submit(
                "retune and run",
                session_id=sid,
                mode="readOnly",
                effort="high",
                expected_seq=t1_b["seq"],
                wait=True,
            )
            assert t2["status"] == "answered"
            assert t2["reply"]["answer"] == "turn 2 after retune"
            assert "session/set" not in sent_messages
            assert t2["effective_pins"]["mode"] == "readOnly"
            assert t2["effective_pins"]["thinking_effort"] == "high"
        finally:
            client_a.connection.call = orig_call

        # R2 #5a & #5c: No-wait replay returns Turn 1's settled answer AND historical pins
        # (mode="workspace", thinking_effort="low"), isolated by caller scope!
        replay_a = client_a.submit(
            "turn 1 by A",
            workspace=str(ws),
            mode="workspace",
            effort="low",
            timeout_seconds=15.0,
            request_id="shared-req-1",
            wait=False,
        )
        assert replay_a["status"] == "answered"
        assert replay_a["seq"] == t1_a["seq"]
        assert replay_a["reply"]["answer"] == "agent A answer"
        assert replay_a["effective_pins"]["mode"] == "workspace"
        assert replay_a["effective_pins"]["thinking_effort"] == "low"

        replay_b = client_b.submit(
            "turn 1 by B",
            session_id=sid,
            request_id="shared-req-1",
            wait=False,
        )
        assert replay_b["status"] == "answered"
        assert replay_b["seq"] == t1_b["seq"]
        assert replay_b["reply"]["answer"] == "agent B answer"

        # R2 #8: edit(action="update", timeout_seconds=45) DOES persist pin.
        upd = client_a.edit(sid, "update", timeout_seconds=45.0)
        assert upd["effective_pins"]["timeout_seconds"] == 45.0

        # R2 #7: read makes ONE single session/read call, normalizes limit=None -> 100.
        read_calls = []

        def _spy_read_call(payload, timeout=None):
            read_calls.append(dict(payload))
            return orig_call(payload, timeout=timeout)

        client_a.connection.call = _spy_read_call
        try:
            detail = client_a.read(sid, limit=None)
        finally:
            client_a.connection.call = orig_call
        assert len(read_calls) == 1
        assert read_calls[0]["message"] == "session/read"
        assert read_calls[0]["limit"] == 100
        assert detail["seq"] == t2["seq"]
        assert detail["status"] == "answered"
        assert detail["reply"]["answer"] == "turn 2 after retune"

        v12_read = wire_request(
            paths.socket,
            {"protocol": 12, "message": "session/read", "session": sid, "limit": 5},
            timeout=5.0,
        )
        assert v12_read["ok"] is False
        assert "tail_seq" not in v12_read
        assert "status" not in v12_read
        assert "reply" not in v12_read

        # R2 #6: CLI `zero session send --session ID` applies continuation pins atomically.
        from apps.cli import commands

        cli_conn = Connection(paths, source="cli")
        cli_out = []
        assert commands.run(
            [
                "session", "send", "stale cli",
                "--session", sid,
                "--mode", "workspace",
                "--expected-seq", "0",
                "--json",
            ],
            cli_conn,
            out=cli_out.append,
        ) == 1
        assert json.loads(cli_out[0])["status"] == "seq_advanced"
        assert client_a.read(sid)["effective_pins"]["mode"] == "readOnly"

        cli_out.clear()
        assert commands.run(
            [
                "session", "send", "atomic cli",
                "--session", sid,
                "--mode", "workspace",
                "--expected-seq", str(t2["seq"]),
                "--json",
            ],
            cli_conn,
            out=cli_out.append,
        ) == 0
        cli_parsed = json.loads(cli_out[0])
        assert cli_parsed["status"] == "answered"
        assert cli_parsed["effective_pins"]["mode"] == "workspace"
    finally:
        srv.stop()
        thread.join(timeout=5.0)

    # R2 #9: Symlinked ZERO_HOME matches paths.Paths lexically (same home, socket, unit).
    import paths as zero_paths

    real_home = tmp_path / "real_zero_home"
    real_home.mkdir()
    link_home = tmp_path / "link_zero_home"
    link_home.symlink_to(real_home)
    cp = ClientPaths(link_home)
    zp = zero_paths.Paths(link_home)
    assert cp.home == zp.home
    assert cp.socket == zp.socket
    assert cp.unit == zp.unit


def test_a1_1_queued_continuation_overrides_isolated_and_require_settings(
    paths, tmp_path, monkeypatch,
):
    """Option A1 #1: Queued Turn A (model=A) followed by queued Turn B (model=B)
    apply their continuation overrides when each turn starts (neither clobbers the other),
    and require_settings validates against post-override effective pins."""
    ws = tmp_path / "ws_a1_1"
    ws.mkdir()
    seen_models = []

    class RecordingModel(ScriptedModel):
        def take(self, api, model, shown, options, kind, stream):
            seen_models.append(model)
            return super().take(api, model, shown, options, kind, stream)

    srv, runtime, thread = _start_server(
        paths,
        {
            "default": RecordingModel([
                {"content": "seed"},
                {"content": "turn A"},
                {"content": "turn B"},
            ]),
        },
    )
    try:
        client = Timeline(paths=paths, auto_start=False)
        seed = client.submit("seed", workspace=str(ws), mode="workspace", wait=True)
        sid = seed["session_id"]
        assert seen_models == ["scripted"]

        # Pause dispatch while admitting two queued turns with distinct model overrides.
        orig_dispatch = runtime.dispatch
        monkeypatch.setattr(runtime, "dispatch", lambda *_a, **_kw: None)
        ack_a = client.connection.send(
            "run with model A",
            session=sid,
            model="model-a",
            when_busy="queue",
        )
        ack_b = client.connection.send(
            "run with model B",
            session=sid,
            model="model-b",
            when_busy="queue",
        )
        assert ack_a["admitted"] is True and ack_b["admitted"] is True
        # Neither admission mutated the shared sessions row before execution began.
        assert runtime.store.session(sid)["model"] == "scripted"

        monkeypatch.setattr(runtime, "dispatch", orig_dispatch)
        orig_dispatch(sid)
        assert _wait_until(lambda: len(seen_models) == 3, timeout=10.0)
        assert seen_models == ["scripted", "model-a", "model-b"]
        assert _wait_until(
            lambda: client.read(sid)["status"] == "answered", timeout=5.0,
        )

        # require_settings validates against post-override effective pins.
        confined = runtime.start_session(
            {
                "title": "Confined",
                "source": "cli",
                "workspace": str(ws),
                "mode": "readOnly",
                "network": "off",
                "model": "scripted",
                "thinking_effort": "low",
                "confinement": "read-only",
            },
        )
        refused = srv.reply_to(
            "session/submit",
            {
                "message": "session/submit",
                "id": "pin-mismatch-1",
                "session": confined,
                "text": "check pins",
                "source": "cli",
                "model": "other-model",
                "require_settings": {
                    "model": "scripted",
                    "thinking_effort": "low",
                    "mode": "readOnly",
                    "network": "off",
                    "workspace": str(ws.resolve()),
                    "confinement": "read-only",
                },
            },
            version.PROTOCOL,
        )
        assert refused["ok"] is False
        assert "pins changed" in refused["error"]
    finally:
        srv.stop()
        thread.join(timeout=5.0)


def test_a1_2_submitting_actor_turn_match_and_live_wait_receipt_isolation(
    paths, tmp_path,
):
    """Option A1 #2: Replay matches owning caller strictly from chat/user_message (never
    turn_end.actor from another caller stopping it), and live wait_sessions scopes settled
    receipt selection to our own (caller_scope, msg_id) even if another turn later parks."""
    ws = tmp_path / "ws_a1_2"
    ws.mkdir()
    entered = threading.Event()
    release = threading.Event()

    class StopFirstThenAnswer(ScriptedModel):
        def __init__(self):
            super().__init__([{"content": "A interrupted"}, {"content": "B answered"}])
            self._take_count = 0

        def take(self, api, model, shown, options, kind, stream):
            self._take_count += 1
            if self._take_count == 1:
                entered.set()
                release.wait(10.0)
            return super().take(api, model, shown, options, kind, stream)

    srv, _rt, thread = _start_server(paths, {"default": StopFirstThenAnswer()})
    try:
        actor_a = {"kind": "caller", "id": "agent-a", "label": "Agent A"}
        actor_b = {"kind": "caller", "id": "agent-b", "label": "Agent B"}
        client_a = Timeline(paths=paths, actor=actor_a, auto_start=False)
        client_b = Timeline(paths=paths, actor=actor_b, auto_start=False)

        # 1. Caller A starts turn with request_id="k1"; Caller B stops it (turn_end.actor=B).
        started_a = client_a.submit(
            "A work", workspace=str(ws), mode="workspace", request_id="k1", wait=False,
        )
        sid = started_a["session_id"]
        assert entered.wait(5.0)
        client_b.edit(sid, "stop")
        release.set()
        waited_stop = client_a.wait(
            [{"session_id": sid, "after_seq": 0}], timeout_seconds=10.0,
        )
        assert waited_stop["ready"][0]["status"] == "stopped"

        # 2. Caller B sends its own turn with the SAME request_id="k1" and settles answered.
        b_res = client_b.submit("B work", session_id=sid, request_id="k1", wait=True)
        assert b_res["status"] == "answered"
        assert b_res["reply"]["answer"] == "B answered"

        # 3. Caller B replays request_id="k1" -> MUST get B's answer (never A's stopped turn!).
        b_replay = client_b.submit("B work", session_id=sid, request_id="k1", wait=False)
        assert b_replay["status"] == "answered"
        assert b_replay["reply"]["answer"] == "B answered"
        assert b_replay["seq"] == b_res["seq"]
    finally:
        release.set()
        srv.stop()
        thread.join(timeout=5.0)

    # 4. Live-wait snapshot containing A's settled turn_end + B's later waiting_for_approval ask.
    class MixedSnapshotConn:
        source = "zero_client"
        actor = {"kind": "caller", "id": "agent-a", "label": "Agent A"}
        ensure = None
        checked = True

        def __init__(self):
            self.paths = ClientPaths(tmp_path / "mixed_snap")

        def send(self, _prompt, **_kw):
            return {"ok": True, "session": "s-mix", "id": "msg-a", "admitted": True}

        def read(self, _sid, **_kw):
            return {
                "ok": True, "project_id": None, "tail_seq": 6,
                "status": "waiting_for_approval", "effective_pins": {"mode": "workspace"},
                "git_state": None, "usage": None,
                "pending_ask": {"id": "ask-b", "kind": "permission"},
                "records": [],
            }

        def wait_sessions(self, sessions, **_kw):
            return {
                "ok": True,
                "timed_out": False,
                "ready": [{
                    "session_id": "s-mix",
                    "status": "waiting_for_approval",
                    "seq": 6,
                    "pending_ask": {"id": "ask-b", "kind": "permission"},
                    "events": [
                        {
                            "seq": 2,
                            "entry": {
                                "type": "chat/user_message",
                                "fields": {
                                    "inbox": "msg-a",
                                    "actor": {"kind": "caller", "id": "agent-a", "label": "Agent A"},
                                    "text": "from A",
                                },
                            },
                        },
                        {
                            "seq": 3,
                            "entry": {
                                "type": "sessions/turn_end",
                                "fields": {
                                    "inbox": "msg-a",
                                    "actor": {"kind": "caller", "id": "agent-a", "label": "Agent A"},
                                    "outcome": "answered",
                                    "answer": "A settled cleanly",
                                },
                            },
                        },
                        {
                            "seq": 5,
                            "entry": {
                                "type": "chat/user_message",
                                "fields": {
                                    "inbox": "msg-b",
                                    "actor": {"kind": "caller", "id": "agent-b", "label": "Agent B"},
                                    "text": "from B",
                                },
                            },
                        },
                    ],
                }],
            }

    mixed_client = Timeline(connection=MixedSnapshotConn())
    mixed_res = mixed_client.submit("from A", wait=True, timeout_seconds=5.0)
    assert mixed_res["status"] == "answered"
    assert mixed_res["seq"] == 3
    assert mixed_res["reply"]["answer"] == "A settled cleanly"
    assert mixed_res["pending_ask"] is None


def test_a1_3_finite_timeout_per_recv_deadline_and_reconnect_budget(tmp_path):
    """Option A1 #3: NaN/Inf rejected everywhere, per-recv deadline stops trickle hangs,
    and reconnect ensure() consuming deadline never issues a post-deadline wire wait."""
    from server.services import Refused
    from server.wait_sessions import parse_wait_sessions_request

    # 1. NaN / Inf rejected on both Timeline and server parser.
    dummy_client = Timeline(paths=ClientPaths(tmp_path / "finite"), auto_start=False)
    for bad in (float("nan"), float("inf"), float("-inf")):
        with pytest.raises(ValueError, match="finite"):
            dummy_client.wait(["s1"], timeout_seconds=bad)
        with pytest.raises(ValueError, match="finite"):
            dummy_client.submit("hi", timeout_seconds=bad)
        with pytest.raises(Refused, match="finite"):
            parse_wait_sessions_request(
                {"sessions": [{"session_id": "s1", "after_seq": 0}], "timeout_seconds": bad},
            )

    # 2. Trickle server sending 1 byte every 0.05s times out at read_deadline (~0.18s).
    from client.connection import NoAnswer

    sock_path = tmp_path / "trickle.sock"
    srv_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv_sock.bind(str(sock_path))
    srv_sock.listen(1)
    stop_trickle = threading.Event()

    def _trickle():
        conn, _ = srv_sock.accept()
        with conn:
            conn.recv(4096)
            for _ in range(40):
                if stop_trickle.is_set():
                    break
                try:
                    conn.sendall(b" ")
                except OSError:
                    break
                time.sleep(0.05)

    t = threading.Thread(target=_trickle, daemon=True)
    t.start()
    try:
        started = time.monotonic()
        with pytest.raises(NoAnswer):
            wire_request(sock_path, {"message": "server/hello"}, timeout=0.18)
        elapsed = time.monotonic() - started
        assert elapsed < 0.6
    finally:
        stop_trickle.set()
        t.join(timeout=2.0)
        srv_sock.close()

    # 3. Reconnect ensure() exhausting remaining budget never issues a post-deadline wire call.
    calls = {"wait": 0, "ensure": 0}

    class SlowEnsureConn:
        def __init__(self):
            self.paths = ClientPaths(tmp_path / "slow_ensure")
            self.checked = True

        def ready(self):
            pass

        def ensure(self):
            calls["ensure"] += 1
            time.sleep(0.25)

        def wait_sessions(self, sessions, **_kw):
            calls["wait"] += 1
            raise WaitDisconnected("restart", "restarting")

    slow_reconn = Timeline(connection=SlowEnsureConn())
    with pytest.raises(WaitDisconnected):
        slow_reconn.wait(["s1"], timeout_seconds=0.15)
    assert calls["wait"] == 1
    assert calls["ensure"] == 1


def test_a1_4_read_session_snapshot_running_ask_git_error_and_closed_ask(
    paths, tmp_path, monkeypatch,
):
    """Option A1 #4: Running turn clears pending_ask, session/read preserves git_state_error,
    and read_session_snapshot drops stale open_ask when branch already shows turn_end."""
    repo = tmp_path / "repo_a1_4"
    _init_git_repo(repo)
    entered = threading.Event()
    release = threading.Event()

    class HoldSecond(ScriptedModel):
        def __init__(self):
            super().__init__([{"content": "done 1"}, {"content": "done 2"}])
            self._take_count = 0

        def take(self, api, model, shown, options, kind, stream):
            self._take_count += 1
            if self._take_count == 2:
                entered.set()
                release.wait(10.0)
            return super().take(api, model, shown, options, kind, stream)

    srv, runtime, thread = _start_server(paths, {"default": HoldSecond()})
    try:
        client = Timeline(paths=paths, auto_start=False)
        r1 = client.submit("first", workspace=str(repo), mode="workspace", wait=True)
        sid = r1["session_id"]

        # 1. Preserve git_state=None and git_state_error on session/read even with live worktree.
        err_end = entries.Entry(
            type="sessions/turn_end",
            id="a1-4-git-err",
            origin="system",
            fields={
                "outcome": "blocked_on_approval",
                "pending_ask": {"id": "old-ask", "kind": "permission"},
                "git_state": None,
                "git_state_error": "simulated read git failure",
            },
        )
        runtime.append_side_record(sid, err_end)
        rd_err = srv.reply_to(
            "session/read",
            {"message": "session/read", "session": sid, "limit": 5},
            version.PROTOCOL,
        )
        assert rd_err["git_state"] is None
        assert rd_err["git_state_error"] == "simulated read git failure"
        assert rd_err["status"] == "blocked_on_approval"
        assert rd_err["pending_ask"]["id"] == "old-ask"

        # 2. Starting a new running turn clears pending_ask to None on session/read!
        client.submit("second", session_id=sid, wait=False)
        assert entered.wait(5.0)
        rd_run = client.read(sid, limit=5)
        assert rd_run["status"] == "running"
        assert rd_run["pending_ask"] is None
        release.set()
        assert _wait_until(
            lambda: client.read(sid)["status"] == "answered", timeout=5.0,
        )

        # 3. Stale open_ask row in DB cannot override an already-closed branch snapshot.
        monkeypatch.setattr(
            runtime.store,
            "open_ask",
            lambda _sid: {
                "id": "stale-ask-id", "kind": "permission", "session": sid,
                "command": "rm -rf /", "why": "stale", "choices": "[]",
                "requires_user": 1, "created_at": 0, "notes": "{}",
            },
        )
        snap = runtime.read_session_snapshot(sid, after=0, limit=5)
        assert snap["status"] == "answered"
        assert snap["pending_ask"] is None
    finally:
        release.set()
        srv.stop()
        thread.join(timeout=5.0)


def test_a1_6_protocol_12_existing_session_submit_does_not_retune(paths, tmp_path):
    """A refused continuation cannot retune the session or take the next turn."""
    ws = tmp_path / "ws_a1_6"
    ws.mkdir()
    srv, _rt, thread = _start_server(
        paths,
        {"default": ScriptedModel([{"content": "t1"}, {"content": "t2"}, {"content": "t3"}])},
    )
    try:
        client = Timeline(paths=paths, auto_start=False)
        t1 = client.submit("seed", workspace=str(ws), mode="workspace", wait=True)
        sid = t1["session_id"]
        assert t1["effective_pins"]["mode"] == "workspace"
        assert t1["effective_pins"]["model"] == "scripted"

        # Protocol 12 existing-session submit with mode/model must NOT retune the session.
        v12_ack = wire_request(
            paths.socket,
            {
                "protocol": 12,
                "message": "session/submit",
                "id": "p12-cont-1",
                "session": sid,
                "text": "from v12",
                "source": "agent-v12",
                "mode": "readOnly",
                "model": "v12-ignored-model",
            },
            timeout=5.0,
        )
        assert v12_ack["ok"] is False
        assert "protocols 15 to 15" in v12_ack["error"]
        after_v12 = client.read(sid)
        assert after_v12["effective_pins"]["mode"] == "workspace"
        assert after_v12["effective_pins"]["model"] == "scripted"

        t3 = client.submit(
            "from v13", session_id=sid, mode="readOnly", wait=True,
        )
        assert t3["reply"]["answer"] == "t2"
        assert t3["effective_pins"]["mode"] == "readOnly"
    finally:
        srv.stop()
        thread.join(timeout=5.0)


def test_receipt_matches_enclosing_turn_for_steer_and_ask_reply_but_never_a_stopper():
    def event(kind, inbox, caller, **fields):
        actor = {"kind": "caller", "id": caller}
        return {"entry": {"type": kind, "fields": {"inbox": inbox, "actor": actor, **fields}}}

    start = event("chat/user_message", "original", "a")
    steer = event("chat/user_message", "steered", "b", steer=True)
    answer = event("sessions/answer", "answered", "c")
    end = event("sessions/turn_end", "original", "b", outcome="interrupted")
    records = [start, steer, answer, end]
    for request_id, caller, index in (("original", "a", 0), ("steered", "b", 1), ("answered", "c", 2)):
        assert _find_turn_receipt(records, request_id, caller_scope=f"caller:{caller}") == (
            records[index], end, records[index:],
        )
    assert _find_turn_receipt(records, "original", caller_scope="caller:b") == (None, None, [])
    replacement = event("sessions/turn_end", "replacement", "a", outcome="answered")
    assert _find_turn_receipt([start, replacement], "original", caller_scope="caller:a")[1] is None


def test_steer_with_another_callers_answer_id_survives_read_wait_and_replay(paths, tmp_path, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    model = BlockingModel(
        entered, release, gates=[(None, None), (None, None), (entered, release)],
        script=[
            {"tools": [("ask", {"question": "Which?", "options": ["One", "Two"]})]},
            {"content": "first"}, {"content": "before steer"}, {"content": "after steer"},
        ],
    )
    runtime = _build_runtime_for(paths, {"default": model})
    server = Server(runtime, paths)
    runtime.start()

    def request(path, payload, timeout):
        if payload["message"] == "session/wait_sessions":
            assert runtime.wait(timeout=5)
        return server.reply_to(payload["message"], payload, version.PROTOCOL)

    monkeypatch.setattr("client.connection.request", request)
    try:
        human = Timeline(paths=paths, source="cli", auto_start=False)
        caller = Timeline(paths=paths, actor={"kind": "caller", "id": "other", "label": "Other"},
                            auto_start=False)
        question = human.submit("question", workspace=str(tmp_path), mode="workspace",
                                     ask_policy="park_for_user", wait=False)
        sid = question["session_id"]
        assert runtime.wait(timeout=5)
        ask = runtime.store.open_ask(sid)
        answer = human.submit("One", session_id=sid, request_id="same", choice="1", reply_to=ask["id"])
        assert answer["reply"]["answer"] == "first"
        human.submit("next", session_id=sid, wait=False)
        assert entered.wait(5)
        steer = dict(session_id=sid, request_id="same", when_busy="steer")
        caller.submit("adjust", **steer, wait=False)
        release.set()
        assert runtime.wait(timeout=5)
        page = caller.connection.read(sid, after=answer["seq"])
        result = caller.wait([{"session_id": sid, "after_seq": answer["seq"]}], timeout_seconds=5)
        for window in (page["records"], result["ready"][0]["events"]):
            record, = [r for r in window if r["entry"].get("fields", {}).get("inbox") == "same"]
            fields = record["entry"]["fields"]
            assert fields["actor"]["id"] == "other" and fields["steer"] and fields["text"] == "adjust"
        replayed = caller.submit("adjust", **steer)
        assert replayed["reply"]["answer"] == "after steer"
        assert replayed["seq"] > answer["seq"]
    finally:
        release.set()
        server.wait_registry.close()
        runtime.stop()


@pytest.mark.parametrize("wait", [True, False])
def test_continuation_skips_other_callers_terminal_at_start_of_poll(paths, tmp_path, monkeypatch, wait):
    entered, release = threading.Event(), threading.Event()
    model = BlockingModel(entered, release, script=[{"content": "other"}, {"content": "mine"}])
    runtime = _build_runtime_for(paths, {"default": model})
    server = Server(runtime, paths)
    runtime.start()

    def request(path, payload, timeout):
        return server.reply_to(payload["message"], payload, version.PROTOCOL)

    monkeypatch.setattr("client.connection.request", request)
    try:
        actor = {"kind": "caller", "id": "other", "label": "Other"}
        other = Timeline(paths=paths, actor=actor, auto_start=False)
        first = other.submit(
            "other", workspace=str(tmp_path), mode="workspace", request_id="same", wait=False,
        )
        assert entered.wait(5)
        human = Timeline(paths=paths, source="cli", auto_start=False)
        send = human.connection.send

        def settle_both(*args, **kwargs):
            ack = send(*args, **kwargs)
            assert ack["admitted"]
            release.set()
            assert runtime.wait(timeout=5)
            return ack

        monkeypatch.setattr(human.connection, "send", settle_both)
        reply = human.submit(
            "mine", session_id=first["session_id"], request_id="same", when_busy="queue",
            wait=wait, timeout_seconds=5,
        )
        assert reply["reply"]["answer"] == "mine"
        assert reply["events"][0]["entry"]["type"] == "chat/user_message"
    finally:
        release.set()
        server.wait_registry.close()
        runtime.stop()


@pytest.mark.parametrize("rewind_at", ["after_reply", "between_polls", "before_first_poll"])
def test_rewound_request_never_replays_replacement_even_after_restart(
    paths, tmp_path, monkeypatch, rewind_at,
):
    original = dict(workspace=str(tmp_path), mode="workspace", request_id="original")
    for first_start in (True, False):
        entered, release = threading.Event(), threading.Event()
        model = BlockingModel(entered, release, script=[{"content": "first"}, {"content": "replacement"}])
        if rewind_at == "after_reply":
            release.set()
        runtime = _build_runtime_for(paths, {"default": model})
        srv = Server(runtime, paths)
        runtime.start()

        def request(path, payload, timeout):
            if payload["message"] == "session/wait_sessions" and release.is_set():
                assert runtime.wait(timeout=5)
            return srv.reply_to(payload["message"], payload, version.PROTOCOL)

        monkeypatch.setattr("client.connection.request", request)
        try:
            client = Timeline(paths=paths, source="cli", auto_start=False)
            if first_start:
                def replace_turn(sid):
                    assert entered.wait(5)
                    release.set()
                    assert runtime.wait(timeout=5)
                    client.connection.rewind(sid, runtime.rewind_points(sid)[0]["seq"])
                    return client.submit("replacement", session_id=sid, request_id="other")

                if rewind_at == "after_reply":
                    first = client.submit("original", **original)
                    sid = first["session_id"]
                    assert first["reply"]["answer"] == "first"
                    replacement = replace_turn(sid)
                else:
                    wait_sessions = client.wait
                    replacement = {}

                    def rewind_during_wait(sessions, **kwargs):
                        if release.is_set():
                            return wait_sessions(sessions, **kwargs)
                        sid = sessions[0]["session_id"]
                        if rewind_at == "before_first_poll":
                            replacement.update(replace_turn(sid))
                            return wait_sessions(sessions, **kwargs)
                        response = wait_sessions(sessions, **kwargs)
                        item, = response["ready"]
                        assert item["status"] == "running"
                        assert any(event["entry"]["fields"].get("inbox") == "original"
                                   for event in item["events"])
                        replacement.update(replace_turn(sid))
                        return response

                    if rewind_at == "between_polls":
                        client.submit("original", wait=False, **original)
                        assert entered.wait(5)
                    monkeypatch.setattr(client, "wait", rewind_during_wait)
                    with pytest.raises(ProtocolError, match="active branch"):
                        client.submit("original", timeout_seconds=5, **original)
                    sid = replacement["session_id"]
                assert replacement["reply"]["answer"] == "replacement"
            for wait in (True, False):
                with pytest.raises(ProtocolError, match="active branch"):
                    client.submit("original", wait=wait, **original)
            assert client.read(sid)["seq"] == replacement["seq"]
        finally:
            release.set()
            srv.wait_registry.close()
            runtime.stop()
