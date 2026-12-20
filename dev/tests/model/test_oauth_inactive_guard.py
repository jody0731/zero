"""The subscription door performs no I/O in an ordinary model turn."""

import builtins
import fcntl
import io
import os
import sys
from collections import Counter
from pathlib import Path
from time import perf_counter

import httpx2
import pytest

import assembly
from custody import oauth
from operating_system import files
from components.model.service import ModelService
from core import entries
from core.asking import PARK
from dev.evalkit.scripted import ScriptedModel
from server.main import build_runtime
from server.server import Server
from server.store import Store
from server.turn_runner import TurnRunner
from test_runtime import send
from test_siwc import MODEL, completed, install_account, make_kernel, use_kernel


FILE_ACCESS = (
    (files, "open"), (files, "stat"), (files, "lstat"),
    (os, "stat"), (os, "open"), (io, "open"), (builtins, "open"), (Path, "exists"),
)


def test_admission_and_turn_leave_inactive_oauth_alone(paths, tmp_path, monkeypatch):
    counts = Counter()
    original_readlink = os.readlink
    paid = "openai/prism-small"
    monkeypatch.setenv("OPENAI_API_KEY", "fixture")
    from first_party import discover
    discover("openai")
    monkeypatch.setattr("custody.store.Keyring", lambda *_args, **_kwargs: counts.update(["keyring"]))

    def in_oauth():
        frame = sys._getframe(1)
        while frame is not None:
            if frame.f_globals.get("__name__") == oauth.__name__:
                return True
            frame = frame.f_back
        return False

    def is_oauth_path(path):
        try:
            path = Path(os.fsdecode(path))
        except TypeError:
            return False
        return (path.is_relative_to(paths.custody) or path.name in {
            "auth.json", "auth.local.json", "auth.sealed", "custody.lock",
        }) and in_oauth()

    def watch_file(call):
        def counted(path, *args, **kwargs):
            if is_oauth_path(path):
                counts["file"] += 1
            return call(path, *args, **kwargs)
        return counted

    for module, operation in FILE_ACCESS:
        monkeypatch.setattr(module, operation, watch_file(getattr(module, operation)))

    real_flock = fcntl.flock

    def flock(handle, flags):
        try:
            path = original_readlink(f"/proc/self/fd/{handle}")
        except OSError:
            path = ""
        if is_oauth_path(path):
            counts["lock"] += 1
        return real_flock(handle, flags)

    monkeypatch.setattr(fcntl, "flock", flock)

    def watch_sql(call):
        def counted(*args, **kwargs):
            counts["store_calls"] += 1
            frame = sys._getframe(1)
            while frame is not None:
                if frame.f_globals.get("__name__") == oauth.__name__:
                    counts["oauth_sql"] += 1
                    break
                frame = frame.f_back
            return call(*args, **kwargs)
        return counted

    monkeypatch.setattr(Store, "query", watch_sql(Store.query))
    monkeypatch.setattr(Store, "write", watch_sql(Store.write))

    def provider(request):
        if str(request.url).endswith("/models"):
            return httpx2.Response(200, json={"models": []})
        return completed("Read.")

    accounts = make_kernel(transport=httpx2.MockTransport(provider))
    use_kernel(monkeypatch, accounts)

    def session(sid, info, log=None, ask=None):
        client = ScriptedModel([{"content": "Read."}]) if info["model"] == paid else None
        return assembly.server_session(paths, sid, info, log=log, ask=ask, client=client)

    start = perf_counter()
    runtime = build_runtime(paths, make_session=session, model=paid, mcp_servers=None)
    zero = Server(runtime, paths)
    runtime.start()

    def turn(model):
        reply = zero.answer({
            "message": "session/submit", "model": model, "text": "Read this.",
            "workspace": str(tmp_path), "id": model, "source": "cli",
        })
        assert reply["ok"] and runtime.wait(timeout=0.6)
        end = runtime.read_branch(reply["session"])[-1].entry
        assert end.get("outcome") == "answered", end.get("error") or end.get("detail")

    try:
        turn(paid)
        assert counts["store_calls"] > 0
        assert {kind: counts[kind] for kind in ("file", "keyring", "lock", "oauth_sql")} == {
            "file": 0, "keyring": 0, "lock": 0, "oauth_sql": 0,
        }
        install_account(accounts)
        counts.clear()
        turn(MODEL)
        assert counts["file"] >= 1
        assert counts["keyring"] == 0
    finally:
        runtime.stop()
        runtime.store.close()
    assert perf_counter() - start < 1


def test_paid_parked_reply_and_boot_reuse_session_info(paths, tmp_path, monkeypatch):
    paid = "openai/prism-small"
    calls = ScriptedModel([
        {"tools": [("ask", {"question": "Continue?", "options": ["yes", "no"]})]},
        {"content": "Plan approved."},
    ])
    monkeypatch.setenv("OPENAI_API_KEY", "fixture")
    from first_party import discover
    discover("openai")
    counts = Counter()
    phase = "turn"

    def watch_sql(call, *, reads_sessions=False):
        def counted(store, *args, **kwargs):
            if reads_sessions and args[0] == "SELECT * FROM sessions WHERE id = ?":
                counts["session", phase, args[1]] += 1
            frame = sys._getframe(1)
            while frame is not None:
                if (frame.f_globals.get("__name__") == TurnRunner.__module__
                        and frame.f_code.co_name == "required_registration"):
                    counts["registration", phase] += 1
                    break
                frame = frame.f_back
            return call(store, *args, **kwargs)
        return counted

    monkeypatch.setattr(Store, "query", watch_sql(Store.query, reads_sessions=True))
    monkeypatch.setattr(Store, "write", watch_sql(Store.write))
    checked = []
    require = ModelService.require_certified_registration

    def check(service, model, effort, registration_id):
        checked.append((phase, model, registration_id))
        return require(service, model, effort, registration_id)

    monkeypatch.setattr(ModelService, "require_certified_registration", check)

    def session(sid, info, log=None, ask=PARK):
        client = calls if info["model"] == paid else None
        return assembly.server_session(paths, sid, info, log=log, ask=ask, client=client)

    start = perf_counter()
    first = build_runtime(paths, session, model=paid, mcp_servers=None)
    try:
        zero = Server(first, paths)
        submitted = zero.answer({
            "message": "session/submit", "id": "plan", "text": "Propose a plan.",
            "workspace": str(tmp_path), "source": "cli",
        })
        assert submitted["admitted"], submitted
        sid = submitted["session"]
        counts.clear()
        first.run_turn(sid, first.store.next_queued(sid))
        assert counts["session", "turn", sid] == 1
        assert counts["registration", "turn"] == 0 and checked == []
        ask = first.store.open_ask(sid)
        assert ask["tool"] == "ask"

        def subscription(request):
            assert request.url.path == "/v1/models"
            return httpx2.Response(200, json={"models": []})

        accounts = make_kernel(transport=httpx2.MockTransport(subscription))
        use_kernel(monkeypatch, accounts)
        install_account(accounts)
        monkeypatch.setattr(first.services["sandbox"], "confinement_error", lambda: None)
        confined = zero.answer({
            "message": "session/start", "model": MODEL, "title": "Council",
            "mode": "readOnly", "confinement": "read-only",
            "thinking_effort": "default",
            "workspace": str(tmp_path), "source": "council",
        })
        assert confined["ok"], confined
        council = confined["session"]
        # A predecessor log whose parked turn has no account pin or inbox row.
        harness = first.harness(council)
        harness.open_turn("Read the brief.", inbox="brief", source="council")
        harness.write("ask", ask="ask-confined", step=0, tool="ask",
                      command="Review plan", notes={"before_model": True})
    finally:
        first.stop()
        first.store.close()

    phase = "boot"
    again = build_runtime(paths, session, model=paid, mcp_servers=None)
    try:
        again.start()
        assert counts["session", "boot", sid] == counts["registration", "boot"] == 0
        assert checked == [("boot", MODEL, None)]
        assert again.store.open_ask(sid)["id"] == ask["id"]
        assert again.store.open_ask(council) is None
        last = again.read_branch(council)[-1].entry
        assert last.get("outcome") == "failed" and "pinned turn" in last.get("detail")

        phase = "admission"
        monkeypatch.setattr(again, "dispatch", lambda *_args: None)
        approved = Server(again, paths).answer({
            "message": "session/submit", "id": "approved", "session": sid,
            "reply_to": ask["id"], "choice": "1", "text": "yes", "source": "cli",
        })
        assert approved["admitted"], approved
        phase = "reply"
        again.run_turn(sid, again.store.next_queued(sid))
        assert counts["session", "reply", sid] == 1
        assert counts["registration", "reply"] == 0 and checked == [("boot", MODEL, None)]
        assert again.read_branch(sid)[-1].entry.get("answer") == "Plan approved."
        assert len(calls.calls) == 2
    finally:
        again.stop()
        again.store.close()
    assert perf_counter() - start < 1


def test_top_level_finish_turn_skips_subagent_sql_and_fs_ops(make_runtime, monkeypatch):
    started_at = perf_counter()
    counts = Counter()
    in_finish_turn = False
    in_turn_ended = False
    wakes = []

    def watch_sql(call):
        def counted(store, *args, **kwargs):
            if in_finish_turn:
                sql = args[0] if args and isinstance(args[0], str) else ""
                frame = sys._getframe(1)
                from_subagents = False
                while frame is not None:
                    mod = frame.f_globals.get("__name__", "")
                    if mod.startswith("components.subagents."):
                        from_subagents = True
                        break
                    frame = frame.f_back
                if from_subagents or "subagents" in sql.lower():
                    counts["subagent_sql"] += 1
                    if in_turn_ended:
                        counts["post_commit_subagent_sql"] += 1
            return call(store, *args, **kwargs)
        return counted

    def watch_fs(call):
        def counted(path, *args, **kwargs):
            if in_finish_turn:
                frame = sys._getframe(1)
                while frame is not None:
                    mod = frame.f_globals.get("__name__", "")
                    if mod.startswith(("components.subagents.", "components.usage.")):
                        counts["subagent_fs"] += 1
                        break
                    frame = frame.f_back
            return call(path, *args, **kwargs)
        return counted

    monkeypatch.setattr(Store, "query", watch_sql(Store.query))
    monkeypatch.setattr(Store, "write", watch_sql(Store.write))
    for module, operation in FILE_ACCESS:
        monkeypatch.setattr(module, operation, watch_fs(getattr(module, operation)))

    real_finish_turn = TurnRunner.finish_turn

    def tracked_finish_turn(self, *args, **kwargs):
        nonlocal in_finish_turn
        in_finish_turn = True
        try:
            return real_finish_turn(self, *args, **kwargs)
        finally:
            in_finish_turn = False

    monkeypatch.setattr(TurnRunner, "finish_turn", tracked_finish_turn)

    runtime = make_runtime({
        "Top": ScriptedModel([{"content": "Top answer."}]),
        "Child": ScriptedModel([{"content": "Child answer."}]),
    })
    runtime.services["mcp_servers"].door = None
    real_turn_ended = runtime.turn_ended

    def tracked_turn_ended(*args, **kwargs):
        nonlocal in_turn_ended
        in_turn_ended = True
        try:
            return real_turn_ended(*args, **kwargs)
        finally:
            in_turn_ended = False

    monkeypatch.setattr(runtime, "turn_ended", tracked_turn_ended)
    try:
        top = send(runtime, "Top", msg_id="top-1")["session"]
        runtime.run_turn(top, runtime.store.next_queued(top))
        assert counts["subagent_sql"] == 0
        assert counts["subagent_fs"] == 0

        # Active-child control: one notice, one wakeup, and zero post-commit subagent re-query.
        counts.clear()
        with monkeypatch.context() as paused:
            paused.setattr(runtime, "wake", lambda sid=None: wakes.append(sid))
            child, problem = runtime.services["subagents"].start(
                top, runtime.live[top], "Do work.", "fresh", "Child", 1,
            )
            assert problem is None
            wakes.clear()
            runtime.run_turn(child, runtime.store.next_queued(child))
        end = runtime.read_branch(child)[-1]
        notice_id = f"subagent:{child}:{end.entry.id}"
        assert runtime.store.deliveries(top, [notice_id]) == {notice_id: "queued"}
        assert wakes == [top]
        assert counts["subagent_sql"] > 0
        assert counts["post_commit_subagent_sql"] == 0
    finally:
        runtime.stop()
        runtime.store.close()
    assert perf_counter() - started_at < 1


def test_declining_parked_confined_top_level_turn_skips_subagent_sql_and_fs_ops(
    paths, tmp_path, monkeypatch,
):
    from core.hooks import Hook, ModelAsk

    class AskBeforeModel(Hook):
        def before_model(self, step):
            return ModelAsk("Review the task", "Unexpected question", {})

    started_at = perf_counter()
    counts = Counter()
    watching = False

    def watch_sql(call):
        def counted(store, *args, **kwargs):
            if watching:
                sql = args[0] if args and isinstance(args[0], str) else ""
                frame = sys._getframe(1)
                from_subagents = False
                while frame is not None:
                    mod = frame.f_globals.get("__name__", "")
                    if mod.startswith("components.subagents."):
                        from_subagents = True
                        break
                    frame = frame.f_back
                if from_subagents or "subagents" in sql.lower():
                    counts["subagent_sql"] += 1
            return call(store, *args, **kwargs)
        return counted

    def watch_fs(call):
        def counted(path, *args, **kwargs):
            if watching:
                frame = sys._getframe(1)
                while frame is not None:
                    mod = frame.f_globals.get("__name__", "")
                    if mod.startswith(("components.subagents.", "components.usage.")):
                        counts["subagent_fs"] += 1
                        break
                    frame = frame.f_back
            return call(path, *args, **kwargs)
        return counted

    scripted = ScriptedModel([])

    def make_session(sid, info, log=None, ask=None):
        session = assembly.server_session(paths, sid, info, log=log, ask=ask, client=scripted)
        session.hooks.hooks.insert(0, AskBeforeModel())
        return session

    runtime = build_runtime(paths, make_session, model="scripted", mcp_servers=None)
    runtime.services["mcp_servers"].door = None
    monkeypatch.setattr(runtime.services["sandbox"], "confinement_error", lambda: None)
    monkeypatch.setattr(Store, "query", watch_sql(Store.query))
    monkeypatch.setattr(Store, "write", watch_sql(Store.write))
    for module, operation in FILE_ACCESS:
        monkeypatch.setattr(module, operation, watch_fs(getattr(module, operation)))
    try:
        zero = Server(runtime, paths)
        pins = {
            "model": "scripted", "thinking_effort": "xhigh", "mode": "readOnly",
            "workspace": str(tmp_path), "confinement": "read-only",
        }
        confined = zero.answer({
            "message": "session/start", "source": "council", "title": "Confined", **pins,
        })
        assert confined["ok"], confined
        sid = confined["session"]
        submitted = zero.answer({
            "message": "session/submit", "session": sid, "text": "Read brief.",
            "source": "council", "id": "confined-turn", "require_settings": pins,
        })
        assert submitted["ok"], submitted
        runtime.start()
        assert runtime.wait(timeout=2)
        ask = runtime.store.open_ask(sid)
        assert ask is not None

        counts.clear()
        watching = True
        try:
            reply = zero.answer({
                "message": "session/stop", "id": "decline-stop", "session": sid,
                "turn": "confined-turn", "decline_ask": ask["id"], "source": "council",
            })
        finally:
            watching = False
        assert reply["ok"] and reply["stopped"], reply
        assert counts["subagent_sql"] == 0
        assert counts["subagent_fs"] == 0
        assert runtime.store.open_ask(sid) is None
        assert runtime.read_branch(sid)[-1].entry.get("outcome") == "declined"
    finally:
        runtime.stop()
        runtime.store.close()
    assert perf_counter() - started_at < 1


def test_top_level_repair_end_and_unstarted_failure_skip_extra_log_reads_and_subagent_sql(
    paths, tmp_path, monkeypatch,
):
    from core.hooks import Hook, ModelAsk
    from sessions.log import Log

    class AskBeforeModel(Hook):
        def before_model(self, step):
            return ModelAsk("Review the task", "Unexpected question", {})

    started_at = perf_counter()
    counts = Counter()
    watching = False
    real_query = Store.query
    real_records = Log.records
    real_refresh = Log._refresh

    def watch_query(store, sql, *args):
        if watching and "subagents" in sql.lower():
            counts["subagent_sql"] += 1
        return real_query(store, sql, *args)

    def watch_records(log, *args, **kwargs):
        if watching:
            frame = sys._getframe(1)
            if frame.f_code.co_name == "write_terminal_record":
                counts["terminal_log_reads"] += 1
        return real_records(log, *args, **kwargs)

    def watch_refresh(log, *args, **kwargs):
        if watching:
            counts["log_refresh"] += 1
        return real_refresh(log, *args, **kwargs)

    scripted = ScriptedModel([])

    def make_session(sid, info, log=None, ask=None):
        session = assembly.server_session(paths, sid, info, log=log, ask=ask, client=scripted)
        session.hooks.hooks.insert(0, AskBeforeModel())
        return session

    runtime = build_runtime(paths, make_session, model="scripted", mcp_servers=None)
    runtime.services["mcp_servers"].door = None
    monkeypatch.setattr(runtime.services["sandbox"], "confinement_error", lambda: None)
    monkeypatch.setattr(Store, "query", watch_query)
    monkeypatch.setattr(Log, "records", watch_records)
    monkeypatch.setattr(Log, "_refresh", watch_refresh)
    try:
        zero = Server(runtime, paths)
        # (a) Confined top-level stop (`repair_end`) does 0 terminal log reads and 0 subagents SQL.
        pins = {
            "model": "scripted", "thinking_effort": "xhigh", "mode": "readOnly",
            "workspace": str(tmp_path), "confinement": "read-only",
        }
        sid = zero.answer({
            "message": "session/start", "source": "council", "title": "Confined", **pins,
        })["session"]
        assert zero.answer({
            "message": "session/submit", "session": sid, "text": "Read brief.",
            "source": "council", "id": "confined-turn", "require_settings": pins,
        })["ok"]
        runtime.start()
        assert runtime.wait(timeout=2)
        ask = runtime.store.open_ask(sid)
        assert ask is not None
        counts.clear()
        watching = True
        try:
            stopped = zero.answer({
                "message": "session/stop", "id": "stop-confined", "session": sid,
                "turn": "confined-turn", "decline_ask": ask["id"], "source": "council",
            })
        finally:
            watching = False
        assert stopped["ok"] and stopped["stopped"]
        assert counts["subagent_sql"] == 0
        assert counts["terminal_log_reads"] == 0

        # (b) Unstarted top-level failure (`end_unstarted_turn` on missing workspace).
        gone_dir = tmp_path / "gone"
        gone_dir.mkdir()
        top_missing = zero.answer({
            "message": "session/start", "source": "council", "title": "Missing",
            "model": "scripted", "thinking_effort": "xhigh", "mode": "readOnly",
            "workspace": str(gone_dir), "confinement": "read-only",
        })["session"]
        gone_dir.rmdir()
        runtime.store.admit("missing-turn", top_missing, "user", "cli", {"text": "Fail early."})
        row = runtime.store.next_queued(top_missing)
        counts.clear()
        watching = True
        try:
            runtime.run_turn(top_missing, row)
        finally:
            watching = False
        assert counts["subagent_sql"] == 0
        assert counts["terminal_log_reads"] == 0
        assert runtime.read_branch(top_missing)[-1].entry.get("outcome") == "failed"

        # (c) Positive control: tracked child subagent reads records and queries subagents.
        with monkeypatch.context() as paused:
            paused.setattr(runtime, "wake", lambda *_: None)
            child, problem = runtime.services["subagents"].start(
                sid, runtime.harness(sid), "Work.", "fresh", "Child", 1,
            )
            assert problem is None
            runtime.store.update_session(child, workspace=str(gone_dir))
            child_row = runtime.store.next_queued(child)
            counts.clear()
            watching = True
            try:
                runtime.run_turn(child, child_row)
            finally:
                watching = False
        assert counts["subagent_sql"] > 0
        assert counts["terminal_log_reads"] > 0
        child_end = runtime.read_branch(child)[-1].entry
        assert child_end.get("terminal_notice")["action"] == "send"
    finally:
        runtime.stop()
        runtime.store.close()
    assert perf_counter() - started_at < 2


def test_crash_after_turn_end_matches_uninterrupted_finish_with_no_turn_receipts(
    make_runtime, monkeypatch,
):
    def snapshot_tables(runtime, sid):
        session_row = dict(runtime.store.session(sid))
        session_row.pop("updated_at", None)
        return {
            "session": session_row,
            "inbox": runtime.store.rows(sid),
            "turn_receipts": runtime.store.query("SELECT * FROM turn_receipts WHERE session = ?", sid),
        }

    # Run both a top-level session and a user fork uninterrupted, then crash right before Store.finish.
    runtime = make_runtime({
        "Top": ScriptedModel([{"content": "Top answer."}, {"content": "Top crashed answer."}]),
        "Fork": ScriptedModel([{"content": "Fork answer."}, {"content": "Fork crashed answer."}]),
    })
    runtime.services["mcp_servers"].door = None
    try:
        top = send(runtime, "Top", msg_id="top-clean")["session"]
        runtime.run_turn(top, runtime.store.next_queued(top))
        fork = runtime.fork_finished(top, "Fork", "cli")
        send(runtime, "Fork", session=fork, msg_id="fork-clean")
        runtime.run_turn(fork, runtime.store.next_queued(fork))
        assert runtime.store.query("SELECT * FROM turn_receipts") == []

        # Crash before Store.finish on a second top-level turn and a second user-fork turn.
        class CrashBeforeFinish(RuntimeError):
            pass

        def cut_before_finish(*_args, **_kwargs):
            raise CrashBeforeFinish()

        send(runtime, "Top", session=top, msg_id="top-crash")
        send(runtime, "Fork", session=fork, msg_id="fork-crash")
        top_row = runtime.store.next_queued(top)
        fork_row = runtime.store.next_queued(fork)
        with monkeypatch.context() as cut:
            cut.setattr(runtime.store, "finish", cut_before_finish)
            with pytest.raises(CrashBeforeFinish):
                runtime.run_turn(top, top_row)
            with pytest.raises(CrashBeforeFinish):
                runtime.run_turn(fork, fork_row)
        assert runtime.store.deliveries(top, ["top-crash"]) == {"top-crash": "delivered"}
        assert runtime.store.deliveries(fork, ["fork-crash"]) == {"fork-crash": "delivered"}
    finally:
        runtime.stop()
        runtime.store.close()

    reopened = make_runtime({
        "Top": ScriptedModel([{"content": "Must not rerun."}]),
        "Fork": ScriptedModel([{"content": "Must not rerun."}]),
    })
    reopened.services["mcp_servers"].door = None
    try:
        reopened.start()
        assert reopened.wait(timeout=5)
        for sid, msg_id in ((top, "top-crash"), (fork, "fork-crash")):
            state = snapshot_tables(reopened, sid)
            assert state["turn_receipts"] == []
            assert state["session"]["state"] == "idle"
            assert state["session"]["log_seq"] == reopened.log(sid).records()[-1].seq
            assert reopened.store.deliveries(sid, [msg_id]) == {msg_id: "done"}
    finally:
        reopened.stop()
        reopened.store.close()


def test_rebuild_ahead_skips_subagents_sql_on_settled_top_level_home(make_runtime, monkeypatch):
    started_at = perf_counter()
    subagent_queries = []
    real_query = Store.query

    def watch_query(store, sql, *args):
        if "subagents" in sql.lower():
            subagent_queries.append(sql)
        return real_query(store, sql, *args)

    seed = make_runtime({
        "Settled": ScriptedModel([{"content": "Done."}]),
        "Child": ScriptedModel([{"content": "Child finished."}]),
    })
    seed.services["mcp_servers"].door = None
    try:
        top = send(seed, "Settled", msg_id="top-1")["session"]
        seed.run_turn(top, seed.store.next_queued(top))
    finally:
        seed.stop()
        seed.store.close()

    boot = make_runtime({"Settled": ScriptedModel([])})
    boot.services["mcp_servers"].door = None
    monkeypatch.setattr(Store, "query", watch_query)
    try:
        subagent_queries.clear()
        boot.rebuild_ahead()
        assert subagent_queries == []

        # Positive control: a log-ahead child subagent queries subagents and projects its terminal.
        with monkeypatch.context() as paused:
            paused.setattr(boot, "wake", lambda *_: None)
            child, problem = boot.services["subagents"].start(
                top, boot.harness(top), "Do work.", "fresh", "Child", 1,
            )
            assert problem is None
            task = boot.store.next_queued(child)
            boot.store.begin(task["arrival"], child)
            child_log = boot.log(child)
            child_log.append("session", model="scripted", mode="workspace")
            child_log.append("user", text="Do work.", inbox=task["id"], source="session")
            end = child_log.append(
                "turn_end", inbox=task["id"], outcome="answered", answer="Child finished.",
                seconds=0.0, agent_seconds=0.0, wait_seconds=0.0,
            )
            boot.store.update_session(child, log_seq=0)
        subagent_queries.clear()
        boot.rebuild_ahead()
        assert subagent_queries
        notice_id = f"subagent:{child}:{end.entry.id}"
        assert boot.store.deliveries(child, [task["id"]]) == {task["id"]: "done"}
        assert boot.store.deliveries(top, [notice_id]) == {notice_id: "queued"}
    finally:
        boot.stop()
        boot.store.close()
    assert perf_counter() - started_at < 1


def test_cold_top_level_recorded_quota_stop_skips_subagent_sql(make_runtime, monkeypatch):
    started_at = perf_counter()
    quota_report = {"provider_code": "insufficient_quota", "message": "Quota reached."}

    # Seed a top-level session with a recorded quota stop on an unfinished delivered turn.
    seed_top = make_runtime({"TopQuota": ScriptedModel([])})
    seed_top.services["mcp_servers"].door = None
    try:
        top = send(seed_top, "TopQuota", msg_id="top-q1")["session"]
        row = seed_top.store.next_queued(top)
        seed_top.store.begin(row["arrival"], top)
        top_log = seed_top.log(top)
        top_log.append("session", model="scripted", mode="workspace", settings={"network": "on"})
        top_log.append("user", text="TopQuota", inbox="top-q1", source="cli")
        top_log.append(entries.root(
            "compaction_failed", "system", reason="line", stop_outcome="quota_exhausted",
            model_failure=quota_report,
        ))
    finally:
        seed_top.stop()
        seed_top.states.clear()
        seed_top.store.close()

    subagent_queries = []
    real_query = Store.query

    def watch_query(store, sql, *args):
        if "subagents" in sql.lower():
            subagent_queries.append(sql)
        return real_query(store, sql, *args)

    cold_top = make_runtime({"TopQuota": ScriptedModel([])})
    cold_top.services["mcp_servers"].door = None
    try:
        with monkeypatch.context() as watch:
            watch.setattr(Store, "query", watch_query)
            watch.setattr(cold_top, "dispatch", lambda *_args: None)
            subagent_queries.clear()
            cold_top.start()
        assert subagent_queries == []
        top_end = cold_top.read_branch(top)[-1].entry
        assert entries.has(top_end, "turn_end") and top_end.get("outcome") == "quota_exhausted"
        assert "terminal_notice" not in (top_end.fields or {})

        # Positive control: tracked child with a cold recorded quota stop queries subagents and emits notice.
        with monkeypatch.context() as paused:
            paused.setattr(cold_top, "wake", lambda *_args: None)
            child, problem = cold_top.services["subagents"].start(
                top, cold_top.harness(top), "Run task.", "fresh", "ChildQuota", 1,
            )
        assert problem is None
        child_row = cold_top.store.next_queued(child)
        cold_top.store.begin(child_row["arrival"], child)
        child_log = cold_top.log(child)
        child_log.append("session", model="scripted", mode="workspace", settings={"network": "on"})
        child_log.append("user", text="Run task.", inbox=child_row["id"], source="session")
        child_log.append(entries.root(
            "compaction_failed", "system", reason="line", stop_outcome="quota_exhausted",
            model_failure=quota_report,
        ))
    finally:
        cold_top.stop()
        cold_top.states.clear()
        cold_top.store.close()

    cold_child = make_runtime({"TopQuota": ScriptedModel([]), "ChildQuota": ScriptedModel([])})
    cold_child.services["mcp_servers"].door = None
    try:
        with monkeypatch.context() as watch:
            watch.setattr(Store, "query", watch_query)
            watch.setattr(cold_child, "dispatch", lambda *_args: None)
            subagent_queries.clear()
            cold_child.start()
        assert subagent_queries
        child_end = cold_child.read_branch(child)[-1]
        assert entries.has(child_end.entry, "turn_end") and child_end.entry.get("outcome") == "quota_exhausted"
        assert child_end.entry.get("terminal_notice")["action"] == "send"
        notice_id = f"subagent:{child}:{child_end.entry.id}"
        assert cold_child.store.deliveries(top, [notice_id]) == {notice_id: "queued"}
    finally:
        cold_child.stop()
        cold_child.store.close()
    assert perf_counter() - started_at < 2


def test_cold_top_level_damaged_quota_stop_skips_subagent_sql(make_runtime, monkeypatch):
    started_at = perf_counter()
    quota_report = {"provider_code": "insufficient_quota", "message": "Quota reached."}

    seed_top = make_runtime({"TopDamaged": ScriptedModel([])})
    seed_top.services["mcp_servers"].door = None
    try:
        top = send(seed_top, "TopDamaged", msg_id="top-dq1")["session"]
        row = seed_top.store.next_queued(top)
        seed_top.store.begin(row["arrival"], top)
        top_log = seed_top.log(top)
        top_log.append("session", model="scripted", mode="workspace", settings={"network": "on"})
        top_log.append("user", text="TopDamaged", inbox="top-dq1", source="cli")
        top_log.append(entries.root(
            "compaction_failed", "system", reason="line", stop_outcome="quota_exhausted",
            model_failure=quota_report,
        ))
        with top_log.path.open("ab") as stream:
            stream.write(b"corrupt trailing line\n")
    finally:
        seed_top.stop()
        seed_top.states.clear()
        seed_top.store.close()

    subagent_queries = []
    real_query = Store.query

    def watch_query(store, sql, *args):
        if "subagents" in sql.lower():
            subagent_queries.append(sql)
        return real_query(store, sql, *args)

    cold_top = make_runtime({"TopDamaged": ScriptedModel([])})
    cold_top.services["mcp_servers"].door = None
    try:
        with monkeypatch.context() as watch:
            watch.setattr(Store, "query", watch_query)
            watch.setattr(cold_top, "dispatch", lambda *_args: None)
            subagent_queries.clear()
            cold_top.start()
        assert subagent_queries == []
        top_end = cold_top.read_branch(top)[-1].entry
        assert entries.has(top_end, "turn_end") and top_end.get("outcome") == "quota_exhausted"
        assert "terminal_notice" not in (top_end.fields or {})

        # Positive control: tracked child with a malformed line after recorded quota stop queries subagents.
        with monkeypatch.context() as paused:
            paused.setattr(cold_top, "wake", lambda *_args: None)
            child, problem = cold_top.services["subagents"].start(
                top, cold_top.harness(top), "Run task.", "fresh", "ChildDamaged", 1,
            )
        assert problem is None
        child_row = cold_top.store.next_queued(child)
        cold_top.store.begin(child_row["arrival"], child)
        child_log = cold_top.log(child)
        child_log.append("session", model="scripted", mode="workspace", settings={"network": "on"})
        child_log.append("user", text="Run task.", inbox=child_row["id"], source="session")
        child_log.append(entries.root(
            "compaction_failed", "system", reason="line", stop_outcome="quota_exhausted",
            model_failure=quota_report,
        ))
        with child_log.path.open("ab") as stream:
            stream.write(b"corrupt child trailing line\n")
    finally:
        cold_top.stop()
        cold_top.states.clear()
        cold_top.store.close()

    cold_child = make_runtime({"TopDamaged": ScriptedModel([]), "ChildDamaged": ScriptedModel([])})
    cold_child.services["mcp_servers"].door = None
    try:
        with monkeypatch.context() as watch:
            watch.setattr(Store, "query", watch_query)
            watch.setattr(cold_child, "dispatch", lambda *_args: None)
            subagent_queries.clear()
            cold_child.start()
        assert subagent_queries
        child_end = cold_child.read_branch(child)[-1]
        assert entries.has(child_end.entry, "turn_end") and child_end.entry.get("outcome") == "quota_exhausted"
        assert child_end.entry.get("terminal_notice")["action"] == "send"
        notice_id = f"subagent:{child}:{child_end.entry.id}"
        assert cold_child.store.deliveries(top, [notice_id]) == {notice_id: "queued"}
    finally:
        cold_child.stop()
        cold_child.store.close()
    assert perf_counter() - started_at < 2
