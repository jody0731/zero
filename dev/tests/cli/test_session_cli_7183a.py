"""CLI parity tests for 7.18.3a `zero session` and `zero project` flags and verbs."""

import json

import pytest

from apps.cli import commands
from dev.tests.cli.test_commands import Recorder


def test_session_list_marks_pinned_sessions_once_in_tree_order():
    fields = dict(updated_at=1, mode="workspace", state="idle", workspace="/work")
    rows = [
        dict(fields, id="a", title="Main"),
        dict(fields, id="b", title="Review", pinned=True, parent="a", started_by="zero"),
        dict(fields, id="c", title="Previous", pinned=True, archived=True),
    ]
    lines = commands.list_sessions(None, rows).splitlines()
    assert [line.split()[0] for line in lines] == ["a", "b", "c"]
    assert lines[1].endswith("Review (subagent)  (pinned)")
    assert "(pinned)" not in lines[0] + lines[2]


def test_session_wait_parses_cursors_and_forwards_wait_sessions(monkeypatch, paths):
    recorder = Recorder(monkeypatch, paths)
    out = []
    code = commands.run(
        [
            "session", "wait", "s1:4",
            "--wait-for", "any_event",
            "--timeout", "12.5",
            "--json",
        ],
        recorder.connection,
        out=out.append,
    )
    assert code == 0
    [sent] = [p for p in recorder.sent if p["message"] == "session/wait_sessions"]
    assert sent["sessions"] == [{"session_id": "s1-abc", "after_seq": 4}]
    assert sent["wait_for"] == "any_event"
    assert sent["timeout_seconds"] == pytest.approx(12.5, abs=0.5)
    parsed = json.loads(out[0])
    assert parsed["timed_out"] is False
    assert parsed["ready"][0]["session_id"] == "s1-abc"


def test_session_wait_rejects_negative_cursor(monkeypatch, paths):
    recorder = Recorder(monkeypatch, paths)
    out = []
    code = commands.run(
        ["session", "wait", "s1:-1"],
        recorder.connection,
        out=out.append,
    )
    assert code == 1


def test_session_cleanup_worktree_flags(monkeypatch, paths):
    recorder = Recorder(monkeypatch, paths)
    out = []
    code = commands.run(
        [
            "session", "cleanup-worktree", "s1",
            "--keep-branch", "--force",
            "--expected-seq", "7",
            "--request-id", "req-clean-1",
            "--json",
        ],
        recorder.connection,
        out=out.append,
    )
    assert code == 0
    [sent] = [p for p in recorder.sent if p["message"] == "session/cleanup_worktree"]
    assert sent["session"] == "s1-abc"
    assert sent["keep_branch"] is True
    assert sent["force"] is True
    assert sent["expected_seq"] == 7
    assert sent["id"] == "req-clean-1"

    recorder2 = Recorder(monkeypatch, paths)
    code2 = commands.run(
        ["session", "cleanup-worktree", "s1", "--drop-branch"],
        recorder2.connection,
        out=[].append,
    )
    assert code2 == 0
    [sent2] = [p for p in recorder2.sent if p["message"] == "session/cleanup_worktree"]
    assert sent2["keep_branch"] is False


def test_session_send_and_start_7183a_flags(monkeypatch, paths, tmp_path):
    ws = tmp_path / "ws_cli"
    ws.mkdir()
    recorder = Recorder(monkeypatch, paths)
    code = commands.run(
        [
            "session", "send", "implement feature",
            "--cd", str(ws),
            "--worktree=feat/alpha",
            "--fork-session", "s1",
            "--fork-seq", "3",
            "--model", "scripted",
            "--writable-path", str(ws),
            "--subagents", "false",
            "--subagent-model", "m/child",
            "--subagent-effort", "low",
            "--skill", "tdd",
            "--skill", "review",
            "--ask-policy", "return_to_caller",
            "--budget-weighted-tokens", "50000",
            "--timeout-seconds", "120",
            "--expected-seq", "2",
            "--request-id", "req-send-1",
            "--no-wait",
            "--json",
        ],
        recorder.connection,
        out=[].append,
    )
    assert code == 0
    [sent] = [p for p in recorder.sent if p["message"] == "session/send"]
    assert sent["worktree"] == "feat/alpha"
    assert sent["fork_session_id"] == "s1-abc"
    assert sent["fork_seq"] == 3
    assert sent["model"] == "scripted"
    assert sent["writable_paths"] == [str(ws.resolve())]
    assert sent["subagents"] is False
    assert sent["subagent_model"] == "m/child"
    assert sent["subagent_effort"] == "low"
    assert sent["skills"] == ["tdd", "review"]
    assert sent["ask_policy"] == "return_to_caller"
    assert sent["budget_weighted_tokens"] == 50000
    assert "timeout_seconds" not in sent
    assert sent["expected_seq"] == 2
    assert sent["id"] == "req-send-1"

    recorder_start = Recorder(monkeypatch, paths)
    code_start = commands.run(
        [
            "session", "start", "Worker",
            "--cd", str(ws),
            "--worktree",
            "--model", "scripted",
            "--ask-policy", "park_for_user",
            "--skill", "tdd",
            "--request-id", "req-start-1",
        ],
        recorder_start.connection,
        out=[].append,
    )
    assert code_start == 0
    [sent_start] = [p for p in recorder_start.sent if p["message"] == "session/start"]
    assert sent_start["worktree"] is True
    assert sent_start["model"] == "scripted"
    assert sent_start["ask_policy"] == "park_for_user"
    assert sent_start["skills"] == ["tdd"]
    assert sent_start["id"] == "req-start-1"


def test_session_set_stop_fork_continue_list_read_flags(monkeypatch, paths, tmp_path):
    ws = tmp_path / "ws_flags"
    ws.mkdir()

    # session set
    rec = Recorder(monkeypatch, paths)
    assert commands.run(
        [
            "session", "set", "s1",
            "--model", "scripted",
            "--ask-policy", "return_to_caller",
            "--writable-path", str(ws),
            "--skill", "tdd",
            "--budget-weighted-tokens", "25000",
            "--timeout-seconds", "45",
            "--expected-seq", "6",
            "--request-id", "req-set-1",
        ],
        rec.connection,
        out=[].append,
    ) == 0
    [sent_set] = [p for p in rec.sent if p["message"] == "session/set"]
    assert sent_set["model"] == "scripted"
    assert sent_set["ask_policy"] == "return_to_caller"
    assert sent_set["writable_paths"] == [str(ws.resolve())]
    assert sent_set["skills"] == ["tdd"]
    assert sent_set["budget_weighted_tokens"] == 25000
    assert sent_set["timeout_seconds"] == 45.0
    assert sent_set["expected_seq"] == 6
    assert sent_set["id"] == "req-set-1"

    # session stop
    rec_stop = Recorder(monkeypatch, paths)
    assert commands.run(
        ["session", "stop", "s1", "--expected-seq", "9", "--request-id", "req-stop-1"],
        rec_stop.connection,
        out=[].append,
    ) == 0
    [sent_stop] = [p for p in rec_stop.sent if p["message"] == "session/stop"]
    assert sent_stop["expected_seq"] == 9
    assert sent_stop["id"] == "req-stop-1"

    # session fork
    rec_fork = Recorder(monkeypatch, paths)
    assert commands.run(
        ["session", "fork", "s1", "--fork-seq", "5", "--request-id", "req-fork-1"],
        rec_fork.connection,
        out=[].append,
    ) == 0
    [sent_fork] = [p for p in rec_fork.sent if p["message"] == "session/fork"]
    assert sent_fork["fork_seq"] == 5
    assert sent_fork["id"] == "req-fork-1"

    # session continue
    rec_cont = Recorder(monkeypatch, paths)
    assert commands.run(
        [
            "session", "continue", "s1",
            "--expected-seq", "10", "--request-id", "req-cont-1", "--no-wait",
        ],
        rec_cont.connection,
        out=[].append,
    ) == 0
    [sent_cont] = [p for p in rec_cont.sent if p["message"] == "session/continue"]
    assert sent_cont["expected_seq"] == 10
    assert sent_cont["id"] == "req-cont-1"

    # session list --state --limit
    rec_list = Recorder(monkeypatch, paths)
    assert commands.run(
        ["session", "list", "--state", "waiting_for_approval", "--limit", "5", "--json"],
        rec_list.connection,
        out=[].append,
    ) == 0
    [sent_list] = [p for p in rec_list.sent if p["message"] == "session/list"]
    assert sent_list["state"] == "waiting_for_approval"
    assert sent_list["limit"] == 5

    # session read --after-seq
    rec_read = Recorder(monkeypatch, paths)
    assert commands.run(
        ["session", "read", "s1", "--after-seq", "3", "--limit", "10", "--json"],
        rec_read.connection,
        out=[].append,
    ) == 0
    [sent_read] = [p for p in rec_read.sent if p["message"] == "session/read"]
    assert sent_read["after"] == 3
    assert sent_read["limit"] == 10


def test_session_wait_survives_bye_and_watch_list_forwards_state_limit(monkeypatch, paths):
    """R1 #13 & #14: CLI `session wait` reconnects on server bye via the conversation timeline,
    and `session list --watch` forwards `--state` and `--limit`."""
    from client import connection as wire

    attempts = {"wait": 0}
    recorded = []

    def fake_request(path, payload, timeout=30):
        recorded.append(payload)
        if payload["message"] == "session/list":
            return {
                "ok": True,
                "sessions": [{
                    "id": "s1-abc", "state": "idle", "mode": "workspace",
                    "model": "m", "workspace": "/w", "title": "A",
                    "updated_at": 0, "ask": None,
                }],
            }
        if payload["message"] == "session/wait_sessions":
            attempts["wait"] += 1
            if attempts["wait"] == 1:
                return {"ok": False, "bye": "restart", "error": "restarting"}
            return {
                "ok": True,
                "timed_out": False,
                "ready": [{
                    "session_id": "s1-abc", "status": "answered", "seq": 5,
                    "last_actor": None, "reply": None, "pending_ask": None,
                    "git_state": None, "usage": None, "events": [],
                }],
            }
        return {"ok": True}

    monkeypatch.setattr(wire, "request", fake_request)
    conn = wire.Connection(paths, source="cli")
    out = []
    code = commands.run(
        ["session", "wait", "s1:0", "--timeout", "5", "--json"],
        conn,
        out=out.append,
    )
    assert code == 0
    assert attempts["wait"] == 2
    wait_calls = [p for p in recorded if p["message"] == "session/wait_sessions"]
    assert wait_calls[0].get("allow_missing") is None
    assert wait_calls[1].get("allow_missing") is True
    assert json.loads(out[0])["ready"][0]["seq"] == 5

    # session list --watch --state --limit
    rec = Recorder(monkeypatch, paths)
    assert commands.run(
        ["session", "list", "--watch", "--state", "idle", "--limit", "3", "--json"],
        rec.connection,
        out=[].append,
    ) == 0
    [watch_req] = [p for p in rec.sent if p["message"] == "session/list" and p.get("watch")]
    assert watch_req["state"] == "idle"
    assert watch_req["limit"] == 3


def test_r2_10_session_send_json_and_no_wait_json_emit_canonical_and_legacy_fields(
    paths, tmp_path,
):
    """R2 #10: Both `zero session send --no-wait --json` and followed `zero session send --json`
    emit all canonical §3.2 receipt keys alongside preserved legacy keys."""
    from client.connection import Connection
    from dev.tests.server.test_wait_sessions_7183a import ScriptedModel, _start_server

    ws = tmp_path / "ws_cli_r2_10"
    ws.mkdir()
    srv, _rt, thread = _start_server(
        paths,
        {"default": ScriptedModel([{"content": "followed ok"}, {"content": "no-wait ok"}])},
    )
    try:
        conn = Connection(paths, source="cli")

        # 1. Followed `zero session send --json`
        out_follow = []
        assert commands.run(
            ["session", "send", "hello", "--cd", str(ws), "--mode", "workspace", "--json"],
            conn,
            out=out_follow.append,
        ) == 0
        followed = json.loads(out_follow[0])
        for key in (
            "ok", "session", "session_id", "project_id", "outcome", "status",
            "answer", "ask", "pending_ask", "seq", "effective_pins",
            "git_state", "usage", "events", "still_running", "tokens", "seconds",
        ):
            assert key in followed, f"missing {key!r} in followed send --json"
        assert followed["ok"] is True
        assert followed["session_id"] == followed["session"]
        assert followed["status"] == "answered"
        assert followed["outcome"] == "answered"
        assert followed["answer"] == "followed ok"
        assert followed["effective_pins"]["mode"] == "workspace"

        # 2. `--no-wait --json`
        out_nowait = []
        assert commands.run(
            [
                "session", "send", "second",
                "--session", followed["session_id"],
                "--no-wait", "--json",
            ],
            conn,
            out=out_nowait.append,
        ) == 0
        nowait = json.loads(out_nowait[0])
        for key in (
            "ok", "session", "id", "admitted", "handled_as",
            "session_id", "project_id", "status", "seq", "effective_pins",
            "reply", "pending_ask", "git_state", "usage", "events",
        ):
            assert key in nowait, f"missing {key!r} in --no-wait --json"
        assert nowait["ok"] is True
        assert nowait["session_id"] == followed["session_id"]
        assert nowait["session"] == followed["session_id"]
        assert nowait["effective_pins"]["mode"] == "workspace"
    finally:
        srv.stop()
        thread.join(timeout=5.0)


def test_a1_5_cli_timeout_wait_only_canonical_status_reply_and_no_wait_replay(
    paths, tmp_path,
):
    """Option A1 #5: `zero session send --timeout-seconds` never persists as a pin,
    Result.as_json normalizes crashed->failed / interrupted->stopped + plain answer reply,
    and `--no-wait --json` replays historical settled receipts identically to the conversation timeline."""
    from client.connection import Connection
    from client.result import Result
    from dev.tests.server.test_wait_sessions_7183a import ScriptedModel, _start_server

    # 1. Result.as_json canonical status normalization and plain-answer reply object.
    for raw_outcome, expected_status in (
        ("crashed", "failed"),
        ("interrupted", "stopped"),
        ("answered", "answered"),
    ):
        res = Result("s-norm")
        res.add({
            "record": {
                "seq": 2,
                "entry": {
                    "type": "sessions/turn_end",
                    "fields": {
                        "outcome": raw_outcome,
                        **({"answer": "plain answer"} if raw_outcome == "answered" else {}),
                    },
                },
            },
        })
        res.add({"settled": {"ask": None, "jobs": []}})
        payload = res.as_json()
        assert payload["status"] == expected_status
        if raw_outcome == "answered":
            assert payload["reply"] == {"answer": "plain answer", "why": "", "next": ""}

    # 2. Live CLI: --timeout-seconds is wait-only (not persisted), and --no-wait --json
    # replays Turn 1's settled receipt after Turn 2 completes.
    ws = tmp_path / "ws_cli_a1_5"
    ws.mkdir()
    srv, _rt, thread = _start_server(
        paths,
        {"default": ScriptedModel([{"content": "turn 1 cli"}, {"content": "turn 2 cli"}])},
    )
    try:
        conn = Connection(paths, source="cli")
        out1 = []
        assert commands.run(
            [
                "session", "send", "first cli",
                "--cd", str(ws),
                "--mode", "workspace",
                "--timeout-seconds", "15",
                "--request-id", "cli-rep-1",
                "--json",
            ],
            conn,
            out=out1.append,
        ) == 0
        t1 = json.loads(out1[0])
        sid = t1["session_id"]
        assert t1["status"] == "answered"
        assert t1["reply"] == {"answer": "turn 1 cli", "why": "", "next": ""}
        assert t1["effective_pins"]["timeout_seconds"] is None

        # Run Turn 2 changing mode to readOnly.
        out2 = []
        assert commands.run(
            [
                "session", "send", "second cli",
                "--session", sid,
                "--mode", "readOnly",
                "--json",
            ],
            conn,
            out=out2.append,
        ) == 0
        assert json.loads(out2[0])["answer"] == "turn 2 cli"

        # Replay Turn 1 via `--no-wait --json` -> returns Turn 1's settled receipt + legacy keys!
        out_rep = []
        assert commands.run(
            [
                "session", "send", "first cli",
                "--cd", str(ws),
                "--mode", "workspace",
                "--timeout-seconds", "15",
                "--request-id", "cli-rep-1",
                "--no-wait", "--json",
            ],
            conn,
            out=out_rep.append,
        ) == 0
        rep = json.loads(out_rep[0])
        assert rep["ok"] is True
        assert rep["admitted"] is False
        assert rep["session"] == sid and rep["session_id"] == sid
        assert rep["status"] == "answered"
        assert rep["reply"]["answer"] == "turn 1 cli"
        assert rep["effective_pins"]["mode"] == "workspace"
        assert rep["events"]
    finally:
        srv.stop()
        thread.join(timeout=5.0)
