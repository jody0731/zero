"""Uncapped default background jobs (max_jobs=0), positive max_jobs approval
threshold, opt-in weighted-token budgets and active-turn timeouts, and always-on
weighted_tokens / elapsed_seconds telemetry."""

import time

import pytest

import assembly
from core import entries, timeline
from core.asking import PARK
from dev.evalkit.scripted import ScriptedModel
from helpers import attach_ask_when, bash
from server.main import build_runtime
from server.server import Server
from sessions.log import Log
from test_jobs import bg, settle, wait_for
from test_park import FakeConsent, go
from test_runtime import run_until_idle, send


def _make_runtime(paths, workspace, models, *, ask_when=None, config=None, limits=None):
    def session(sid, info, log=None, ask=PARK):
        built = assembly.server_session(
            paths,
            sid,
            info,
            log=log,
            ask=ask,
            client=models[info["title"]],
            instructions=None,
            workspace=workspace,
            workspace_writes=True,
            limits={"model_retry_seconds": 0, **(limits or {})},
            config=config,
        )
        return attach_ask_when(built, ask_when, confinement=info.get("confinement"))

    return build_runtime(
        paths,
        session,
        model="scripted",
        make_consent=lambda _: FakeConsent(),
        tick=0.05,
        config=config,
    )


def test_fifteen_concurrent_jobs_at_default_max_jobs_zero_have_zero_popups(paths, tmp_path):
    """Default max_jobs=0 allows 15 concurrent background jobs with zero permission popups."""
    ws = tmp_path / "ws15"
    ws.mkdir()
    launches = [
        ("run_command", {"command": f"sleep 0.25; echo job-{i}", "background": True})
        for i in range(15)
    ]
    models = {
        "burst": ScriptedModel([
            {"tools": launches},
            {"content": "All 15 launched."},
            *({"content": "Noted."} for _ in range(20)),
        ]),
    }
    runtime = _make_runtime(paths, ws, models)
    runtime.start()
    try:
        sid = send(runtime, "burst", mode="workspace")["session"]
        assert wait_for(
            lambda: len(runtime.services["jobs"].store.jobs(session=sid)) == 15,
            timeout=10,
        )
        # Zero asks parked while all 15 background jobs run concurrently.
        assert runtime.store.open_ask(sid) is None
        settle(runtime)
        rows = runtime.services["jobs"].store.jobs(session=sid)
        assert len(rows) == 15
        assert all(row["state"] == "ended" and row["exit_code"] == 0 for row in rows)
        log_records = Log(paths.sessions / f"{sid}.jsonl").records()
        assert not any(entries.has(r.entry, "ask") for r in log_records)
    finally:
        runtime.stop()
        runtime.store.close()


def test_positive_max_jobs_asks_interactive_users_and_refuses_autonomous_workers(
    paths, tmp_path,
):
    """Setting positive max_jobs=N preserves interactive approval in workspace mode and
    refusal for unattended sessions once N jobs are already running."""
    ws = tmp_path / "ws_cap"
    ws.mkdir()
    cfg = lambda: {**assembly.settings.DEFAULTS, "max_jobs": 1}

    # 1. workspace mode: 1st job starts, 2nd job parks a human ask.
    ask_models = {
        "cap-ask": ScriptedModel([
            bg("sleep 3"),
            bg("echo second"),
            {"content": "Done after approval."},
        ]),
    }
    rt_ask = _make_runtime(paths, ws, ask_models, config=cfg, limits={"max_jobs": 1})
    try:
        sid = send(rt_ask, "cap-ask", mode="workspace")["session"]
        go(rt_ask)
        open_ask = rt_ask.store.open_ask(sid)
        assert open_ask is not None
        assert "job" in open_ask["about"].lower() or "running" in open_ask["about"].lower()
    finally:
        rt_ask.stop()
        rt_ask.store.close()

    # 2. workspace mode: 1st job starts, 2nd job is refused without parking.
    ws_models = {
        "cap-ws": ScriptedModel([
            bg("sleep 3"),
            bg("echo blocked"),
            {"content": "Saw refusal."},
        ]),
    }
    rt_ws = _make_runtime(paths, ws, ws_models, config=cfg, limits={"max_jobs": 1})
    try:
        sid = send(rt_ws, "cap-ws", mode="workspace", source="zero", unattended=True)["session"]
        run_until_idle(rt_ws)
        assert rt_ws.store.open_ask(sid) is None
        tool_results = [
            r.entry.get("result")
            for r in Log(paths.sessions / f"{sid}.jsonl").records()
            if entries.has(r.entry, "tool_result")
        ]
        assert any("Not started" in text or "limit" in text.lower() or "running" in text.lower()
                   for text in tool_results[1:])
    finally:
        rt_ws.stop()
        rt_ws.store.close()


def test_opt_in_budget_weighted_tokens_stops_turn_and_blocks_child_spawns(paths, tmp_path):
    """Once weighted_tokens reaches budget_weighted_tokens, the turn ends with
    outcome='budget_exceeded' and further model calls or child spawns are blocked."""
    ws = tmp_path / "ws_budget"
    ws.mkdir()
    models = {
        "budgeted": ScriptedModel([
            {
                "tools": [("run_command", {"command": "echo step1"})],
                "usage": {"prompt_tokens": 200, "completion_tokens": 50},
            },
            # Must never be reached once step 1 exceeds the 100 weighted-token budget.
            {"content": "Should not run."},
        ]),
    }
    runtime = _make_runtime(paths, ws, models)
    try:
        server = Server(runtime, paths)
        started = server.answer({
            "message": "session/start",
            "title": "budgeted",
            "source": "cli",
            "mode": "workspace",
            "workspace": str(ws),
            "budget_weighted_tokens": 100,
        })
        assert started["ok"] is True
        sid = started["session"]
        send(runtime, "go", session=sid)
        run_until_idle(runtime)

        records = Log(paths.sessions / f"{sid}.jsonl").records()
        end = next(r for r in reversed(records) if entries.has(r.entry, "turn_end"))
        assert end.entry.get("outcome") == "budget_exceeded"
        assert len(models["budgeted"].calls) == 1

        # Always-on telemetry is recorded on turn_end and session/read session_usage.
        assert isinstance(end.entry.get("weighted_tokens"), (int, float))
        assert end.entry.get("weighted_tokens") >= 100
        assert isinstance(end.entry.get("elapsed_seconds"), (int, float))
        assert end.entry.get("elapsed_seconds") >= 0.0

        read_reply = server.answer({
            "message": "session/read",
            "session": sid,
            "limit": 0,
            "include_usage": True,
        })
        assert read_reply["ok"] is True
        usage = read_reply["session_usage"]
        assert usage["weighted_tokens"] >= 100
        assert isinstance(usage["elapsed_seconds"], (int, float))

        # Child spawn after parent budget exhaustion fails closed.
        child_id, problem = runtime.services["subagents"].start(
            sid, runtime.harness(sid), "Late child", "fresh", "late", 1,
        )
        assert child_id is None
        assert "budget" in problem.lower()
    finally:
        runtime.stop()
        runtime.store.close()


def test_opt_in_timeout_seconds_triggers_timed_out_and_pauses_while_parked(paths, tmp_path):
    """Active turn timeout_seconds pauses while parked on a human ask, resumes with
    remaining budget on unpark, and records outcome='timed_out' on expiry."""
    ws = tmp_path / "ws_timeout"
    ws.mkdir()

    # 1. Timeout expires mid-tool -> outcome='timed_out'.
    slow_models = {
        "slow": ScriptedModel([
            bash("sleep 10"),
            {"content": "Never reached."},
        ]),
    }
    rt_slow = _make_runtime(paths, ws, slow_models, limits={"command_foreground_seconds": 30})
    try:
        server = Server(rt_slow, paths)
        started = server.answer({
            "message": "session/start",
            "title": "slow",
            "source": "cli",
            "mode": "workspace",
            "workspace": str(ws),
            "timeout_seconds": 0.4,
        })
        assert started["ok"] is True
        sid = started["session"]
        t0 = time.monotonic()
        send(rt_slow, "go", session=sid)
        run_until_idle(rt_slow)
        elapsed = time.monotonic() - t0
        assert elapsed < 5.0
        records = Log(paths.sessions / f"{sid}.jsonl").records()
        end = next(r for r in reversed(records) if entries.has(r.entry, "turn_end"))
        assert end.entry.get("outcome") == "timed_out"
        assert isinstance(end.entry.get("elapsed_seconds"), (int, float))
        assert isinstance(end.entry.get("weighted_tokens"), (int, float))
    finally:
        rt_slow.stop()
        rt_slow.store.close()

    # 2. Timeout pauses while parked on a human ask: sitting parked longer than
    # timeout_seconds must NOT time out while waiting, and answering finishes cleanly!
    park_models = {
        "parked": ScriptedModel([
            bash("echo approved > done.txt"),
            {"content": "Finished after park."},
        ]),
    }
    rt_park = _make_runtime(
        paths,
        ws,
        park_models,
        ask_when=lambda call: "confirm command" if call.name == "run_command" else None,
    )
    try:
        server = Server(rt_park, paths)
        started = server.answer({
            "message": "session/start",
            "title": "parked",
            "source": "cli",
            "mode": "workspace",
            "workspace": str(ws),
            "timeout_seconds": 1.5,
        })
        assert started["ok"] is True
        sid = started["session"]
        send(rt_park, "go", session=sid)
        go(rt_park)
        ask = rt_park.store.open_ask(sid)
        assert ask is not None

        # Wait longer than timeout_seconds while parked; timer must be paused!
        time.sleep(1.8)
        assert rt_park.store.open_ask(sid) is not None
        assert rt_park.store.session(sid)["state"] == "waiting"

        send(rt_park, "yes", session=sid, reply_to=ask["id"], choice="yes")
        run_until_idle(rt_park)
        records = Log(paths.sessions / f"{sid}.jsonl").records()
        end = next(r for r in reversed(records) if entries.has(r.entry, "turn_end"))
        assert end.entry.get("outcome") == "answered"
        assert end.entry.get("answer") == "Finished after park."
    finally:
        rt_park.stop()
        rt_park.store.close()


def test_subagent_timeout_reaps_own_jobs_and_suppresses_descendant_notices_while_notifying_parent(
    paths, visible_dir,
):
    """When a timed-out subagent owns background jobs and a running descendant,
    timeout stops & reaps both, suppresses descendant notices to the timed-out
    subagent, and still delivers the subagent's timed_out notice to its parent."""
    import os
    from pathlib import Path

    ws = visible_dir / "ws_sub_timeout"
    ws.mkdir()
    bg_marker = f"zero-sub-timeout-bg-{os.getpid()}-{time.monotonic_ns()}"
    leaf_marker = f"zero-sub-timeout-leaf-{os.getpid()}-{time.monotonic_ns()}"
    bg_ready = ws / "bg.ready"
    leaf_ready = ws / "leaf.ready"

    def matching_pids(marker):
        needle = marker.encode()
        found = []
        for entry in os.listdir("/proc"):
            if not entry.isdigit():
                continue
            pid = int(entry)
            if pid == os.getpid():
                continue
            try:
                data = Path(f"/proc/{pid}/cmdline").read_bytes()
            except OSError:
                continue
            if needle in data:
                found.append(pid)
        return found

    models = {
        "root": ScriptedModel([
            {"tools": [("start_subagent", {
                "task": "Run timed work.",
                "context": "fresh",
                "title": "mid",
                "turn_timeout_seconds": 1.2,
            })]},
            {"content": "Root launched mid."},
            {"content": "Root heard mid timed out."},
        ]),
        "mid": ScriptedModel([
            {"tools": [
                ("run_command", {
                    "command": f"touch {bg_ready}; exec python3 -c 'import time; time.sleep(60)' {bg_marker}",
                    "background": True,
                }),
                ("start_subagent", {
                    "task": "Run leaf sleep.",
                    "context": "fresh",
                    "title": "leaf",
                }),
            ]},
            bash("sleep 60"),
        ]),
        "leaf": ScriptedModel([
            bash(f"touch {leaf_ready}; exec python3 -c 'import time; time.sleep(60)' {leaf_marker}"),
        ]),
    }
    runtime = _make_runtime(
        paths, ws, models, limits={"command_foreground_seconds": 60},
    )
    runtime.start()
    try:
        root = send(runtime, "root", mode="workspace", workspace=str(ws))["session"]
        assert wait_for(
            lambda: bg_ready.exists() and leaf_ready.exists()
            and bool(matching_pids(bg_marker)) and bool(matching_pids(leaf_marker)),
            timeout=15.0,
        )
        # Wait for mid's 1.2s timeout to fire, reap everything, and notify root.
        assert runtime.wait(timeout=15.0)
        assert matching_pids(bg_marker) == []
        assert matching_pids(leaf_marker) == []

        subagents = runtime.services["subagents"]
        mid = next(row["session"] for row in subagents.store.children(root))
        leaf = next(row["session"] for row in subagents.store.children(mid))

        # mid ended with outcome='timed_out' and received NO descendant/job notices waking it.
        mid_records = Log(paths.sessions / f"{mid}.jsonl").records()
        mid_end = next(r for r in reversed(mid_records) if entries.has(r.entry, "turn_end"))
        assert mid_end.entry.get("outcome") == "timed_out"
        mid_rows = runtime.store.rows(mid)
        assert not any(r["id"].startswith("subagent:") for r in mid_rows)
        assert not any(r["id"].startswith("job:") for r in mid_rows)

        # mid's own background job was settled silently (not left running).
        assert all(
            job["state"] != "running"
            for job in runtime.services["jobs"].store.jobs(session=mid)
        )

        # root (unstopped parent) DID receive mid's timed_out terminal notice!
        root_rows = runtime.store.rows(root)
        assert any(r["id"].startswith(f"subagent:{mid}:") for r in root_rows)
        assert leaf is not None
    finally:
        runtime.stop()
        runtime.store.close()
