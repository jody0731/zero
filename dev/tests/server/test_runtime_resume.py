"""Boot repair and resume tries."""

import json
import os
import sqlite3
import threading
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

import assembly
from components.context import compaction
from components.usage.hooks import BudgetLimit
from components.usage.spend import LogUse, log_use, turn_use
from core import attribution, entries, replay, timeline
from core.control import Control
from core.llm import ModelAuthorizationError
from helpers import assert_history_valid
from paths import session_results_folder
from protocol import version as wire_version

from sessions import entries as stored_entries
from sessions import repair
from sessions.entries import build_record, encode_record
from sessions.log import DamagedLog, Log
from server.main import build_runtime
from server.server import Server
from server.services import Refused
from server.store import Store
from server.turn_runner import MAX_RESUMES
from dev.evalkit.scripted import ScriptedModel
from helpers import bash
from test_resume import CutOff, FailingLog, unique_ids
from test_runtime import (
    log_of, run_until_idle, send,
)


def cut_off(runtime, sid, after=3):
    row = runtime.store.rows(sid)[0]
    session = runtime.harness(sid)
    session.log = FailingLog(session.log.path, after)
    with pytest.raises(CutOff):
        runtime.run_turn(sid, row)
    return row


def test_boot_resumes_before_the_sessions_later_queued_messages(make_runtime, paths):
    first = make_runtime({"original": ScriptedModel([bash("echo first")])})
    sid = send(first, "original", msg_id="m1")["session"]
    cut_off(first, sid)
    send(first, "later", session=sid, msg_id="m2")
    model = ScriptedModel([{"content": "resumed answer"}, {"content": "later answer"}])
    second = make_runtime({"original": model})
    run_until_idle(second)
    records = log_of(paths, sid)
    messages = [r.entry.get("text") for r in records
                if attribution.is_turn_input(r.entry)]
    assert messages == ["original", "later"]
    ends = [r for r in records if entries.has(r.entry, "turn_end")]
    assert [r.entry.get("answer") for r in ends] == ["resumed answer"]
    assert [r.entry.get("inbox") for r in ends] == ["m1"]
    rows = second.store.rows(sid)
    assert [r["resume_count"] for r in rows] == [1, 0]
    assert [r["status"] for r in rows] == ["done", "done"]
    assert any(r.entry.get("closed") == "unknown" for r in records)
    assert len(timeline.turns(records)) == 1
    assert timeline.turns(records)[0]["steers"] == ["later"]
    assert_history_valid(replay.replay(records))


def test_resume_count_is_durable_before_the_model_is_called(make_runtime):
    first = make_runtime({"q": ScriptedModel([bash("true")])})
    sid = send(first, "q")["session"]
    cut_off(first, sid)
    observed = []

    class Counted(ScriptedModel):
        def create(self, *args, **kwargs):
            row = Store(first.paths.db).rows(sid)[0]
            observed.append((row["resume_count"], row["status"]))
            return super().create(*args, **kwargs)

    second = make_runtime({"q": Counted([{"content": "done"}])})
    run_until_idle(second)
    assert observed == [(1, "delivered")]


@pytest.mark.parametrize("saved_answer", [False, True])
def test_three_resumes_include_a_crash_during_resume_then_fail(
    make_runtime, paths, monkeypatch, saved_answer,
):
    first = make_runtime({"q": ScriptedModel([bash("echo first")])})
    sid = send(first, "q", msg_id="m1")["session"]
    cut_off(first, sid)
    answer = "Saved on the third resume."

    def interrupt_handoff(_hook, turn):
        assert turn.answer == answer
        raise CutOff

    for attempt in range(1, 4):
        save_answer = saved_answer and attempt == 3
        script = [{"content": answer}] if save_answer else [bash("echo resumed")]
        model = ScriptedModel(script)
        unique_ids(model)
        runtime = make_runtime({"q": model})
        row = runtime.store.rows(sid)[0]
        runtime.repair(row)
        assert runtime.store.rows(sid)[0]["resume_count"] == attempt
        row = runtime.store.rows(sid)[0]
        session = runtime.harness(sid)
        before = len(session.log.records())
        with monkeypatch.context() as cut:
            if save_answer:
                cut.setattr(BudgetLimit, "turn_end", interrupt_handoff)
            else:
                # The first retry gets through repair and the call. Later cuts leave no writes.
                after = before + 3 if attempt == 1 else before
                session.log = FailingLog(session.log.path, after)
            with pytest.raises(CutOff):
                runtime.run_turn(sid, row)
        if attempt == 1 or save_answer:
            assert len(model.calls) == 1
        else:
            assert model.calls == []
    recovery_model = ScriptedModel([])
    final = make_runtime({"q": recovery_model})
    run_until_idle(final)
    row = final.store.rows(sid)[0]
    assert row["resume_count"] == 3 and row["status"] == "done"
    assert final.store.session(sid)["state"] == ("idle" if saved_answer else "failed")
    records = log_of(paths, sid)
    end, = [record for record in records if entries.has(record.entry, "turn_end")]
    assert end.entry.get("outcome") == ("answered" if saved_answer else "failed")
    if saved_answer:
        assert end.entry.get("answer") == answer
    else:
        assert end.entry.get("detail") == "cut off after 3 resumes"
    assert recovery_model.calls == []
    assert_history_valid(replay.replay(records))


def test_resume_after_retry_and_delivered_steer(make_runtime, paths):
    first = make_runtime({"q": ScriptedModel([])})
    sid = send(first, "q", msg_id="m1")["session"]
    session = first.harness(sid)
    session.open_turn("q", inbox="m1", source="cli")
    row, = first.store.rows(sid)
    first.store.begin(row["arrival"], sid)
    session.write("context/compaction_failed", reason="line", error="Optional handoff reached quota.",
                  model_failure={"provider_code": "insufficient_quota"})
    session.write("retry", step=1, retry=1, error="Connection error.", delay=0)
    steer = "Include the second observation."
    first.store.admit("steer", sid, "user", "cli", {"text": steer, "handled_as": "steered"})
    session.write("user", text=steer, source="cli", inbox="steer", steer=True, mid_turn=True,
                  turn_inbox="m1")
    first.store.mark_steer_done("steer")
    assert first.store.deliveries(sid, ["m1", "steer"]) == {"m1": "delivered", "steer": "done"}

    again_model = ScriptedModel([{"content": "Both observations."}])
    again = make_runtime({"q": again_model})
    run_until_idle(again)

    records = log_of(paths, sid)
    assert records[0].log_format == timeline.LOG_FORMAT
    delivered, = [r.entry for r in records if r.entry.get("inbox") == "steer"]
    assert delivered.get("steer") and delivered.get("turn_inbox") == "m1"
    assert again.store.deliveries(sid, ["m1", "steer"]) == {"m1": "done", "steer": "done"}
    end, = [r.entry for r in records if entries.has(r.entry, "turn_end")]
    assert end.get("outcome") == "answered" and end.get("answer") == "Both observations."
    assert len(again_model.calls) == 1
    assert any(message["role"] == "user" and steer in message["content"]
               for message in again_model.calls[0])


@pytest.mark.parametrize("cut_kind", ["note", "notice"])
def test_repeated_stop_repair_preserves_precrash_work(make_runtime, paths, monkeypatch, cut_kind):
    cut_at = datetime.now().astimezone().replace(microsecond=0) - timedelta(hours=6)
    started_at = cut_at - timedelta(seconds=90)
    first = make_runtime({"q": ScriptedModel([])})
    append = Log.append

    def open_before_restart(log, kind, /, **fields):
        return append(log, kind, **{**fields, "time": started_at.isoformat()})

    try:
        sid = send(first, "q", msg_id="parent")["session"]
        session = first.harness(sid)
        with monkeypatch.context() as clock:
            clock.setattr(Log, "append", open_before_restart)
            session.open_turn("q", inbox="parent", source="cli")
        session.write("step", step=1, seconds=90.0, time=cut_at.isoformat())
        row, = first.store.rows(sid)
        first.store.begin(row["arrival"], sid)
        first.store.admit_stop("stop", sid, "cli", row)
        first.store.write(lambda db: first.store.queue_notice(
            db, "job-notice", sid, "jobs", {"text": "Job finished."},
        ))
    finally:
        first.stop()
        first.store.close()

    def interrupt_stop_repair(log, kind, /, **fields):
        record = append(log, kind, **fields)
        if (cut_kind == "note" and fields.get("kind") == "interrupted"
                or cut_kind == "notice" and fields.get("inbox") == "job-notice"):
            raise CutOff
        return record

    repairing = make_runtime({})
    repairing.services["mcp_servers"].door = None
    try:
        with monkeypatch.context() as cut:
            cut.setattr(Log, "append", interrupt_stop_repair)
            with pytest.raises(CutOff):
                repairing.start()
        assert log_of(paths, sid)[-1].time == cut_at.isoformat()
    finally:
        repairing.stop()
        repairing.store.close()

    again = make_runtime({})
    again.services["mcp_servers"].door = None
    try:
        run_until_idle(again)
        records = log_of(paths, sid)
        note, = [r for r in records if r.entry.get("kind") == "interrupted"]
        notice, = [r for r in records if r.entry.get("inbox") == "job-notice"]
        end, = [r for r in records if entries.has(r.entry, "turn_end")]
        assert note.time == notice.time == end.time == cut_at.isoformat()
        assert end.entry.get("outcome") == "interrupted"
        assert end.entry.get("agent_seconds") == 90.0
        assert all(row["status"] == "done" for row in again.store.rows(sid))
        assert again.live == {}
    finally:
        again.stop()
        again.store.close()


def test_accepted_stop_precedes_resume_cap_with_unfinished_handoff(make_runtime, paths, monkeypatch):
    answer = "Saved closing answer."
    cut_at = datetime.now().astimezone().replace(microsecond=0) - timedelta(hours=6)
    started_at = cut_at - timedelta(seconds=90)
    first = make_runtime({"q": ScriptedModel([{"content": answer}])})
    append = Log.append

    def append_before_crash(log, kind, /, **fields):
        recorded_at = started_at if kind in ("session", "user") else cut_at
        return append(log, kind, **{**fields, "time": recorded_at.isoformat()})

    def stop_before_handoff(_hook, turn):
        assert turn.answer == answer
        first.store.write(lambda db: db.execute(
            "UPDATE inbox SET resume_count = ? WHERE id = ?", (MAX_RESUMES, "parent"),
        ))
        reply = Server(first, paths).answer({
            "message": "session/stop", "session": sid, "id": "stop", "source": "cli",
        })
        assert reply == {
            "ok": True, "stopped": True, "withdrawn": [],
            "stopped_descendants": [], "settled": True,
        }
        raise CutOff

    try:
        sid = send(first, "q", msg_id="parent")["session"]
        with monkeypatch.context() as cut:
            cut.setattr(Log, "append", append_before_crash)
            cut.setattr(BudgetLimit, "turn_end", stop_before_handoff)
            with pytest.raises(CutOff):
                first.run_turn(sid, first.store.next_queued(sid))
        assert first.store.deliveries(sid, ["parent", "stop"]) == {"parent": "delivered", "stop": "queued"}
    finally:
        first.stop()
        first.store.close()

    recovery_model = ScriptedModel([])
    again = make_runtime({"q": recovery_model})
    again.services["mcp_servers"].door = None
    try:
        run_until_idle(again)
        records = log_of(paths, sid)
        end = records[-1]
        assert end.entry.get("outcome") == "interrupted" and end.entry.get("agent_seconds") == 90.0
        assert end.time == cut_at.isoformat()
        assert not any(entries.has(r.entry, "compaction_failed") for r in records)
        assert again.store.deliveries(sid, ["parent", "stop"]) == {"parent": "done", "stop": "done"}
        assert recovery_model.calls == []
    finally:
        again.stop()
        again.store.close()


@pytest.mark.parametrize("blocked_at", ["log", "lock"])
def test_boot_isolates_session_io_errors_until_permissions_are_restored(
    make_runtime, paths, capsys, blocked_at,
):
    first = make_runtime({"Affected": ScriptedModel([]),
                          "Healthy": ScriptedModel([{"content": "First answer."}])})
    try:
        sid = send(first, "Affected", msg_id="affected")["session"]
        session = first.harness(sid)
        session.open_turn("Affected", inbox="affected", source="cli")
        path = session.log.path
        row, = first.store.rows(sid)
        first.store.begin(row["arrival"], sid)
        healthy = send(first, "Healthy", msg_id="healthy-first")["session"]
        first.run_turn(healthy, first.store.next_queued(healthy))
        send(first, "Still healthy?", session=healthy, msg_id="healthy-next")
    finally:
        first.stop()
        first.store.close()

    healthy_model = ScriptedModel([{"content": "Healthy answered again."}])
    again = make_runtime({"Healthy": healthy_model})
    again.services["mcp_servers"].door = None
    if blocked_at == "lock":
        protected, mode = again.session_lock(sid).path, 0o000
        protected.touch(mode=0o600, exist_ok=True)
    else:
        protected, mode = path, 0o000
    saved = path.read_bytes()
    original_mode = protected.stat().st_mode & 0o777
    protected.chmod(mode)
    try:
        run_until_idle(again)
        assert again.blocked == {sid}
        output = capsys.readouterr().out
        assert f"Skipping boot rebuild for {sid}" in output and "Permission denied" in output
        assert again.store.deliveries(sid, ["affected"]) == {"affected": "delivered"}
        assert again.store.session(sid)["state"] == "running"
        assert log_of(paths, healthy)[-1].entry.get("answer") == "Healthy answered again."
    finally:
        protected.chmod(original_mode)
        again.stop()
        again.store.close()
    assert path.read_bytes() == saved

    recovered_model = ScriptedModel([{"content": "Recovered answer."}])
    repaired = make_runtime({"Affected": recovered_model})
    repaired.services["mcp_servers"].door = None
    try:
        run_until_idle(repaired)
        assert not repaired.blocked
        end, = [r.entry for r in log_of(paths, sid) if entries.has(r.entry, "turn_end")]
        assert end.get("inbox") == "affected"
        assert repaired.store.deliveries(sid, ["affected"]) == {"affected": "done"}
        assert end.get("outcome") == "answered" and end.get("answer") == "Recovered answer."
        assert len(recovered_model.calls) == 1
    finally:
        repaired.stop()
        repaired.store.close()


@pytest.mark.parametrize("damage", [
    "json", "entry", "tokens", "tool_result", "valid_tokens",
    "mixed_offsets", "sequence",
])
def test_broken_log_keeps_the_work_of_a_tool_call(
    make_runtime, paths, tmp_path, monkeypatch, damage,
):
    token_case = "tokens" in damage
    valid_tokens = "valid" in damage
    invalid_transition = damage in ("mixed_offsets", "sequence")
    accepted_stop = token_case or invalid_transition
    cut_at = datetime.now().astimezone().replace(microsecond=0) - timedelta(hours=6)
    started_at = cut_at - timedelta(seconds=90)
    model = ScriptedModel([
        {"tools": [("usage", {})]},
        {"content": "A saved observation."},
    ])
    # Each assistant entry records the price in effect at inference.
    with (paths.home / "models.toml").open("a", encoding="utf-8") as models:
        models.write("models.scripted.price = [0.5, 2, 4]\n")
    first = make_runtime({"q": model})
    append = Log.append

    def append_before_crash(log, kind, /, **fields):
        recorded_at = started_at if kind in ("session", "user") else cut_at
        if kind == "session":
            assert tuple(fields["settings"]["price"]) == (0.5, 2, 4)
        if kind == "assistant":
            assert tuple(fields["price"]) == (0.5, 2, 4)
        return append(log, kind, **{**fields, "time": recorded_at.isoformat()})

    def interrupt_before_handoff(_hook, turn):
        assert turn.answer == "A saved observation."
        raise CutOff

    try:
        sid = send(first, "q", msg_id="parent", mode="full")["session"]
        with monkeypatch.context() as cut:
            cut.setattr(Log, "append", append_before_crash)
            cut.setattr(BudgetLimit, "turn_end", interrupt_before_handoff)
            with pytest.raises(CutOff):
                first.run_turn(sid, first.store.next_queued(sid))
        session = first.live[sid]
        path = session.log.path
        pending = session.log.unfinished_turn()
        started, = [r for r in pending if entries.has(r.entry, "tool_result")]
        if damage == "tool_result":
            pending = pending[:pending.index(started)]
        settings = session.log.settings_now()
        use = turn_use(pending, settings, now=cut_at.isoformat())
        assert use.seconds == 90.0 and use.weighted_tokens > 0 and use.dollars > 0
        if accepted_stop:
            parent, = first.store.rows(sid)
            first.store.admit_stop("accepted-stop", sid, "cli", parent)
        healthy = send(first, "Healthy", msg_id="healthy")["session"]
    finally:
        first.stop()
        first.store.close()

    again = make_runtime({"Healthy": ScriptedModel([{"content": "Healthy answered."}])})
    again.services["mcp_servers"].door = None
    lines = path.read_bytes().splitlines(keepends=True)
    if damage == "tool_result":
        index, = [i for i, line in enumerate(lines) if json.loads(line)["seq"] == started.seq]
        lines[index] = b"damaged tool result\n"
    elif token_case or invalid_transition:
        records = [json.loads(line) for line in lines]
        bad = next(row for row in reversed(records) if row["entry"]["type"] == "chat/assistant_reply")
        bad["seq"] = records[-1]["seq"] + 1
        bad["entry"]["id"] = "zero-prompt"
        bad["entry"]["created_at"] = (cut_at if valid_tokens else cut_at + timedelta(hours=1)).isoformat()
        bad["entry"]["fields"].update(
            prompt_tokens=0, cached_tokens=0,
            completion_tokens=7 if valid_tokens or invalid_transition else "damaged",
        )
        if damage == "mixed_offsets":
            bad["entry"]["created_at"] = cut_at.replace(tzinfo=None).isoformat()
            with pytest.raises(ValueError, match="timestamps"):
                Log(path).append("assistant", time=bad["entry"]["created_at"])
        elif damage == "sequence":
            bad["seq"] = records[-1]["seq"]
        if invalid_transition:
            assert log_use(path, now=cut_at.isoformat()) == use
        lines.append(json.dumps(bad).encode() + b"\n")
        if not valid_tokens:
            bad["seq"] += 1
            bad["entry"]["id"] = "untrusted"
            bad["entry"]["fields"]["completion_tokens"] = 700
            lines.append(json.dumps(bad).encode() + b"\n")
    else:
        lines.append(b"broken whole line\n" if damage == "json" else b'{"seq": 500, "entry": {}}\n')
    original = b"".join(lines)
    path.write_bytes(original)
    if invalid_transition:
        with pytest.raises(DamagedLog):
            Log(path).records()
        assert log_use(path) == use
    prefix = Log(path).read_prefix()
    if valid_tokens:
        assert prefix.invalid_offset is None
        use.add_call(prefix.last, settings)
    else:
        assert prefix.last == pending[-1] and prefix.cutoff_at == cut_at.isoformat()
        if damage == "tool_result":
            assert prefix.invalid_offset == sum(map(len, lines[:index]))
        else:
            suffix = b"".join(lines[-2:] if token_case or invalid_transition else lines[-1:])
            assert prefix.invalid_offset == len(original) - len(suffix)
    try:
        run_until_idle(again)
        assert log_use(path) == use
        assert again.store.deliveries(sid, ["parent"]) == {"parent": "done"}
        assert again.read_branch(healthy)[-1].entry.get("answer") == "Healthy answered."
        assert path.read_bytes().startswith(original)
        end = again.read_branch(sid)[-1]
        assert end.entry.get("outcome") == ("interrupted" if accepted_stop else "crashed")
        assert end.entry.get("agent_seconds") == 90.0
        assert end.time == cut_at.isoformat()
        if accepted_stop:
            assert again.store.deliveries(sid, ["accepted-stop"]) == {"accepted-stop": "done"}
            assert log_use(path) == use
            meter = again.read_log(sid).context_meter()
            assert meter["tokens"] == (7 if valid_tokens else
                                      timeline.context_meter(pending)["tokens"])
            if valid_tokens:
                before = turn_use(pending, settings)
                assert log_use(path).completion_tokens - before.completion_tokens == 7
    finally:
        again.stop()
        again.store.close()


def test_broken_parked_log_retires_the_open_question(make_runtime, paths):
    first = make_runtime({"q": ScriptedModel([{"tools": [("ask", {"question": "Which one?"})]}])})
    try:
        sid = send(first, "q", msg_id="parent")["session"]
        first.run_turn(sid, first.store.next_queued(sid))
        ask = first.store.open_ask(sid)
        path = first.read_log(sid).path
        assert first.read_branch(sid)[-1].entry.id == ask["id"]
    finally:
        first.stop()
        first.store.close()

    again = make_runtime({})
    again.services["mcp_servers"].door = None
    with path.open("ab") as log:
        log.write(b"damaged line after the question\n")
    try:
        run_until_idle(again)
        assert again.store.deliveries(sid, ["parent"]) == {"parent": "done"}
        assert again.store.open_ask(sid) is None and again.settled(sid)["ask"] is None
        stale = Server(again, paths).answer({
            "message": "session/submit", "id": "reply", "session": sid, "reply_to": ask["id"],
            "text": "The first one.", "source": "cli",
        })
        assert not stale["ok"] and "no longer waits" in stale["error"]
    finally:
        again.stop()
        again.store.close()


def test_boot_syncs_a_clean_authorization_receipt_before_settling_the_ask(make_runtime, monkeypatch):
    first = make_runtime({"Open": ScriptedModel([{"tools": [("ask", {"question": "Which one?"})]}])})
    sid = send(first, "Open", msg_id="parent")["session"]
    first.run_turn(sid, first.store.next_queued(sid))
    ask = first.store.open_ask(sid)
    first.store.admit("reply", sid, "user", "cli", {"text": "First", "reply_to": ask["id"]})
    lock = first.session_lock(sid)
    lock.acquire()
    log = first.log(sid, lock)
    owner = next(row for row in first.store.rows(sid) if row["id"] == "parent")
    log_stat = log.path.stat()
    fsync = os.fsync
    attempts = []

    def cut_before_sync(fd):
        stat = os.fstat(fd)
        if (stat.st_dev, stat.st_ino) == (log_stat.st_dev, log_stat.st_ino):
            attempts.append(fd)
            raise OSError("Fixture lost its log sync.")
        return fsync(fd)

    try:
        pending = log.unfinished_turn()
        with monkeypatch.context() as cut:
            cut.setattr(os, "fsync", cut_before_sync)
            with pytest.raises(OSError, match="lost its log sync"):
                first.turn_runner.deny_resumption(
                    log, owner, pending, ModelAuthorizationError("Fixture authorization denied."),
                    parked=timeline.parked_ask(pending, current_turn=True),
                )
        receipt = log.records()[-1]
        assert receipt.entry.get("disposition") == timeline.AUTHORIZATION_DENIED
        assert log.read_prefix().invalid_offset is None
    finally:
        lock.release()
        first.state(sid).clear_harness()
        first.stop()
        first.store.close()

    for fail_sync in (True, False):
        again = make_runtime({})
        again.services["mcp_servers"].door = None
        try:
            with monkeypatch.context() as cut:
                if fail_sync:
                    cut.setattr(os, "fsync", cut_before_sync)
                run_until_idle(again)
            applied = again.store.query("SELECT id FROM turn_receipts WHERE session = ?", sid)
            assert len(attempts) == 2
            if fail_sync:
                assert applied == [] and again.blocked == {sid}
                assert again.store.open_ask(sid)["id"] == ask["id"]
                assert again.store.deliveries(sid, ["parent", "reply"]) == {
                    "parent": "delivered", "reply": "queued",
                }
            else:
                assert applied == [{"id": receipt.entry.id}] and not again.blocked
                assert again.store.open_ask(sid) is None
                assert again.store.deliveries(sid, ["parent", "reply"]) == {
                    "parent": "done", "reply": "done",
                }
            assert [r for r in again.read_records(sid) if entries.has(r.entry, "turn_end")] == [receipt]
        finally:
            again.stop()
            again.store.close()


def test_restored_sqlite_projects_the_repaired_turn_before_a_later_answer(
    make_runtime, paths, tmp_path, monkeypatch,
):
    cutoff_at = datetime.now().astimezone().replace(microsecond=0) - timedelta(hours=6)
    started_at = cutoff_at - timedelta(seconds=90)
    snapshot = tmp_path / "before-repair.sqlite"
    first = make_runtime({"Opening": ScriptedModel([])})
    sid = send(first, "Opening", msg_id="parent")["session"]
    append = Log.append

    def clock(log, kind, /, **fields):
        recorded_at = started_at if kind in ("session", "user") else cutoff_at
        if kind == "session":
            fields["settings"] = {**fields["settings"], "price": (0.5, 2, 4), "reference_price": (0.5, 2, 4)}
        return append(log, kind, **{**fields, "time": recorded_at.isoformat()})

    try:
        session = first.harness(sid)
        with monkeypatch.context() as fixed:
            fixed.setattr(Log, "append", clock)
            session.open_turn("Opening", inbox="parent", source="cli")
            session.write("assistant", step=1, prompt_tokens=80, cached_tokens=10, completion_tokens=10,
                          entries=(entries.make("text", fields={"text": "Saved work."}),))
        parent, = first.store.rows(sid)
        first.store.begin(parent["arrival"], sid)
        first.store.admit_stop("stop", sid, "cli", parent)
        path = session.log.path
        use = turn_use(session.log.unfinished_turn(), session.log.settings_now(), now=cutoff_at.isoformat())
        assert use.seconds == 90 and use.dollars > 0
    finally:
        first.stop()
        first.store.close()
    with closing(sqlite3.connect(paths.db)) as db, closing(sqlite3.connect(snapshot)) as saved:
        db.backup(saved)

    model = ScriptedModel([{"content": "Later answer."}])
    writer = make_runtime({"Opening": model})
    writer.services["mcp_servers"].door = None
    with path.open("ab") as stream:
        stream.write(b"damaged after the parent work\n")
    try:
        run_until_idle(writer)
        receipt = writer.read_records(sid)[-1]
        assert receipt.time == cutoff_at.isoformat()
        assert send(writer, "Follow up.", session=sid, msg_id="later")["admitted"]
        assert writer.wait(timeout=3) and model.done
        later = writer.read_records(sid)[-1]
        assert later.entry.get("answer") == "Later answer."
        contents = path.read_bytes()
    finally:
        writer.stop()
        writer.store.close()
    with closing(sqlite3.connect(snapshot)) as saved, closing(sqlite3.connect(paths.db)) as db:
        saved.backup(db)

    for _ in range(2):
        unexpected = ScriptedModel([])
        again = make_runtime({"Opening": unexpected})
        again.services["mcp_servers"].door = None
        try:
            run_until_idle(again)
            assert log_use(path).weighted_tokens >= use.weighted_tokens
            assert again.store.query("SELECT id FROM turn_receipts WHERE session = ?", sid) == [
                {"id": receipt.entry.id},
            ]
            assert again.store.deliveries(sid, ["parent", "stop"]) == {"parent": "done", "stop": "done"}
            state = again.store.session(sid)
            assert state["state"] == "idle" and state["log_seq"] == state["end_seq"] == later.seq
            assert path.read_bytes() == contents and unexpected.calls == [] and not again.blocked
        finally:
            again.stop()
            again.store.close()


@pytest.mark.parametrize("cut_before_receipt", [False, True])
def test_damaged_first_record_resettles_the_inbox_and_allows_a_followup(make_runtime, monkeypatch, cut_before_receipt):
    first = make_runtime({"Opening": ScriptedModel([])})
    sid = send(first, "Opening", msg_id="parent")["session"]
    try:
        session = first.harness(sid)
        session.open_turn("Opening", inbox="parent", source="cli")
        parent, = first.store.rows(sid)
        first.store.begin(parent["arrival"], sid)
        original_row = first.store.session(sid)
        path = session.log.path
        original = b"unreadable first record\n" + path.read_bytes().split(b"\n", 1)[1]
    finally:
        first.stop()
        first.store.close()

    model = ScriptedModel([{"content": "Follow-up answer."}])
    runtime = make_runtime({"Opening": model})
    runtime.services["mcp_servers"].door = None
    path.write_bytes(original)
    if cut_before_receipt:
        def cut(*args, **kwargs):
            raise OSError("Fixture cut after the recovered header.")

        try:
            with monkeypatch.context() as dropped:
                dropped.setattr(repair, "record_failure", cut)
                run_until_idle(runtime)
            assert runtime.blocked == {sid}
            assert runtime.store.deliveries(sid, ["parent"]) == {"parent": "delivered"}
            assert timeline.pending_header_repair(Log(path).records(), sid) == "parent"
        finally:
            runtime.stop()
            runtime.store.close()
        runtime = make_runtime({"Opening": model})
        runtime.services["mcp_servers"].door = None

    try:
        run_until_idle(runtime)
        header, receipt = runtime.read_records(sid)
        assert timeline.matches_repair_header(header, sid)
        assert header.entry.get("model") == original_row["model"]
        assert header.entry.get("row")["title"] == original_row["title"]
        assert receipt.entry.get("inbox") == "parent" and receipt.entry.get("outcome") == "crashed"
        assert runtime.store.deliveries(sid, ["parent"]) == {"parent": "done"}
        assert model.calls == [] and path.read_bytes().startswith(original)
        assert send(runtime, "Follow up.", session=sid, msg_id="follow-up")["admitted"]
        assert runtime.wait(timeout=3) and len(model.calls) == 1
        contents = path.read_bytes()
    finally:
        runtime.stop()
        runtime.store.close()

    for _ in range(2):
        again = make_runtime({})
        try:
            run_until_idle(again)
            records = again.read_records(sid)
            assert records[0].log_format == timeline.LOG_FORMAT
            assert again.read_header(sid) == header
            assert [r.entry.get("inbox") for r in records if entries.has(r.entry, "turn_end")] == [
                "parent", "follow-up",
            ]
            assert records[-1].entry.get("answer") == "Follow-up answer."
            assert again.store.query("SELECT id FROM turn_receipts WHERE session = ?", sid) == [
                {"id": receipt.entry.id},
            ]
            assert not again.blocked and path.read_bytes() == contents
        finally:
            again.stop()
            again.store.close()


def test_empty_parked_log_recovers_its_sqlite_ask_owner(make_runtime):
    seed = make_runtime({})
    sid = send(seed, "Choose an observation.", msg_id="parent")["session"]
    log = seed.log(sid)
    cutoff_at = (datetime.now().astimezone() - timedelta(hours=6)).replace(microsecond=0)
    try:
        row = seed.store.next_queued(sid)
        seed.store.begin(row["arrival"], sid)
        log.append("session", model="scripted", mode="workspace")
        log.append("user", text="Choose an observation.", inbox="parent", source="cli")
        ask = log.append("ask", tool="ask", kind="question", command="Which observation?",
                         why="", reason="", time=cutoff_at.isoformat())
        seed.store.park(sid, ask, "parent")
        log.path.write_bytes(b"")
    finally:
        seed.stop()
        seed.store.close()

    model = ScriptedModel([])
    for _ in range(2):
        boot = make_runtime({"Choose an observation.": model})
        boot.services["mcp_servers"].door = None
        try:
            run_until_idle(boot)
            header, receipt = boot.read_records(sid)
            assert timeline.matches_repair_header(header, sid)
            assert receipt.entry.get("inbox") == "parent" and receipt.entry.get("outcome") == "crashed"
            assert receipt.time == cutoff_at.isoformat()
            assert receipt.entry.id == timeline.repair_receipt_id(sid, "parent")
            assert log.path.read_bytes().count(receipt.entry.id.encode()) == 1
            assert boot.store.deliveries(sid, ["parent"]) == {"parent": "done"}
            assert boot.store.query("SELECT status, closed_at FROM asks WHERE id = ?", ask.entry.id) == [
                {"status": "cancelled", "closed_at": cutoff_at.timestamp()},
            ]
            assert not boot.blocked and model.calls == []
        finally:
            boot.stop()
            boot.store.close()


@pytest.mark.parametrize("billing", ["api", "subscription"])
def test_first_model_call_after_header_repair_keeps_session_prices(paths, tmp_path, monkeypatch, billing):
    model = "priced/fixture"
    (paths.home / "models.toml").write_text(
        '[priced]\nurl = "https://priced.example.test/v1"\napi = "chat_completions"\n'
        f'context_window = 65536\nbilling = "{billing}"\nprice = [1, 2, 4]\n',
    )
    active_models = {}

    def build_session(sid, info, log=None, ask=None):
        return assembly.server_session(paths, sid, info, log=log, ask=ask,
                                       client=active_models[info["title"]], instructions=None)

    def bootable():
        return build_runtime(paths, build_session, model=model, mcp_servers=None)

    def queue(runtime, text, inbox, sid=None):
        request = {"message": "session/submit", "text": text, "id": inbox,
                   "workspace": str(tmp_path), "mode": "full", "source": "cli"}
        if sid is not None:
            request["session"] = sid
        reply = Server(runtime, paths).answer(request)
        assert reply["admitted"], reply
        return reply["session"]

    first = bootable()
    cases = {}
    try:
        for label in ("Intact", "Damaged"):
            active_models[label] = ScriptedModel([])
            inbox = f"initial-{label}"
            sid = queue(first, label, inbox)
            session = first.harness(sid)
            session.open_turn(label, inbox=inbox, source="cli")
            row = first.store.next_queued(sid)
            first.store.begin(row["arrival"], sid)
            cases[label] = (sid, session.log.path)
            if label == "Intact":
                session.write("turn_end", inbox=inbox, outcome="interrupted", agent_seconds=0.0)
                first.store.finish(row["arrival"], sid, "idle", session.log.last_seq)
    finally:
        first.stop()
        first.store.close()
    _, damaged = cases["Damaged"]
    damaged.write_bytes(b"unreadable header\n" + damaged.read_bytes().split(b"\n", 1)[1])

    class PricedModel(ScriptedModel):
        def take(self, *args, **kwargs):
            branch = Log(self.log_path).branch()
            settings = timeline.settings_now(branch)
            assert settings["billing"] == billing and settings["reference_price"] == (1, 2, 4)
            assert settings["price"] == ((1, 2, 4) if billing == "api" else None)
            return super().take(*args, **kwargs)

    second = bootable()
    for label, (_, path) in cases.items():
        scripted = PricedModel([
            {"tools": [("usage", {})],
             "prompt_tokens": 100, "completion_tokens": 20},
            {"content": "Complete.", "prompt_tokens": 0, "completion_tokens": 0},
        ])
        scripted.log_path = path
        active_models[label] = scripted
    try:
        run_until_idle(second)
        assert all(not scripted.calls for scripted in active_models.values())
        assert Log(damaged).first_record().entry.get("settings").get("price") is None
        with monkeypatch.context() as queued:
            queued.setattr(second, "dispatch", lambda *_: None)
            for label, (sid, _) in cases.items():
                inbox = f"follow-up-{label}"
                queue(second, "Check the result.", inbox, sid)
        second.dispatch()
        assert second.wait(timeout=3)
        assert all(len(scripted.calls) == 2 for scripted in active_models.values())
        assert len([rec for rec in Log(damaged).records() if timeline.is_switch(rec)]) == 1
    finally:
        second.stop()
        second.store.close()

    reopened = bootable()
    try:
        run_until_idle(reopened)
        for label, (_, path) in cases.items():
            use = LogUse(path).read()
            usage = reopened.services["session_usage"].session_usage(cases[label][0])
            assert use.weighted_tokens == usage["weighted_tokens"] == 180
            if billing == "api":
                assert use.dollars == usage["dollars"] == pytest.approx(0.00028)
            else:
                assert use.dollars is usage["dollars"] is None
    finally:
        reopened.stop()
        reopened.store.close()


def test_fork_never_applies_an_inherited_denial(make_runtime, monkeypatch):
    first = make_runtime({})
    first.services["mcp_servers"].door = None
    sid = send(first, "Denied parent", msg_id="parent")["session"]
    try:
        log = first.log(sid)
        log.append("session", model="scripted", mode="workspace", system_prompt="Fixture prompt.")
        log.append("user", inbox="parent", source="cli", text="Denied parent")
        first.store.begin(first.store.next_queued(sid)["arrival"], sid)
        receipt = log.append("turn_end", inbox="parent", outcome="failed", disposition=timeline.AUTHORIZATION_DENIED)
        run_until_idle(first)
        assert first.store.session(sid)["state"] == "failed"
        assert first.store.query("SELECT id FROM turn_receipts WHERE session = ?", sid) == [{"id": receipt.entry.id}]
        child = first.fork(sid)["session"]["id"]
    finally:
        first.stop()
        first.store.close()

    for _ in range(2):
        runtime = make_runtime({})
        runtime.services["mcp_servers"].door = None
        completed = []
        monkeypatch.setattr(runtime, "turn_ended", lambda sid, *args, **kwargs: completed.append(sid))
        try:
            run_until_idle(runtime)
            assert runtime.store.session(child)["state"] == "idle"
            assert runtime.store.session(child)["end_seq"] == 0
            assert runtime.store.query("SELECT id FROM turn_receipts WHERE session = ?", child) == []
            assert runtime.read_records(child)[-1] == receipt
            assert completed == []
        finally:
            runtime.stop()
            runtime.store.close()


def test_historical_answered_receipt_passes_its_own_reply_to_auto_speak(make_runtime, tmp_path, monkeypatch):
    import httpx2
    from components.model.apis import UtilityService
    from components.model.apis.tts import DeepSeekSpeech

    runtime = make_runtime({})
    monkeypatch.setenv("DEEPSEEK_API_KEY", "fixture")
    from first_party import discover

    discover("deepseek")
    primary = "deepseek/swift"
    author = "openai_chatgpt/prism-pro"
    sid = send(runtime, "First question", msg_id="parent", model=primary)["session"]
    log = runtime.log(sid)
    log.append("session", model=primary, mode="workspace", settings={"auto_speak": "on", "model": primary})
    log.append("user", inbox="parent", source="cli", text="First question")
    runtime.store.begin(runtime.store.next_queued(sid)["arrival"], sid)
    original = log.append("assistant", step=1, fallback=author,
                          entries=(entries.make("text", fields={"text": "Original answer."}),))
    snapshot = tmp_path / "before-receipt.sqlite"
    with closing(sqlite3.connect(snapshot)) as saved:
        runtime.store.db.backup(saved)
    try:
        receipt = log.append("turn_end", inbox="parent", outcome="answered", answer="Original answer.",
                             disposition=timeline.AUTHORIZATION_DENIED)
        log.append("user", inbox="later", source="cli", text="Second question")
        later = log.append("assistant", step=1, entries=(entries.make("text", fields={"text": "Later answer."}),))
        last = log.append("turn_end", inbox="later", outcome="answered", answer="Later answer.")
        assert original.entry.id != later.entry.id
        # The writer had already committed both turns before restoring the old database.
        runtime.store.rebuild(sid, SimpleNamespace(state="idle", end_seq=last.seq, log_seq=last.seq,
                                                  asks=[], open_turn=None, inbox={"parent": "done"}),
                              log.records(), receipt=receipt)
    finally:
        runtime.stop()
        runtime.store.close()
    with closing(sqlite3.connect(snapshot)) as saved, closing(sqlite3.connect(runtime.paths.db)) as db:
        saved.backup(db)

    delivered, paid_calls = [], []
    paid_tts = UtilityService("deepseek", "DeepSeek", DeepSeekSpeech.endpoint("https://api.deepseek.com"),
                              DeepSeekSpeech, None, "environment")

    def respond(request):
        paid_calls.append(request)
        return httpx2.Response(400)

    for _ in range(2):
        restored = make_runtime({})
        restored.services["mcp_servers"].door = None
        media = restored.services["media"]
        monkeypatch.setattr(media.speech, "_services_provider", lambda: {"deepseek": paid_tts})
        monkeypatch.setattr(media.speech, "transport", httpx2.MockTransport(respond))
        heard = threading.Event()
        synthesize = media._speak_reply

        def speak(sid, reply_id, text, model, tts_setting, **options):
            delivered.append((sid, reply_id, text, model, tts_setting))
            try:
                return synthesize(sid, reply_id, text, model, tts_setting, **options)
            finally:
                heard.set()

        monkeypatch.setattr(media, "_speak_reply", speak)
        try:
            run_until_idle(restored)
            if not delivered:
                assert heard.wait(timeout=2)
            assert delivered == [(sid, original.entry.id, "Original answer.", author, "auto")]
            assert paid_calls == []
            row = restored.store.session(sid)
            assert row["log_seq"] == row["end_seq"] == last.seq
            assert restored.store.query("SELECT id FROM turn_receipts WHERE session = ?", sid) == [
                {"id": receipt.entry.id},
            ]
        finally:
            restored.stop()
            restored.store.close()


@pytest.mark.parametrize("recovery", ["denied", "damaged"])
def test_later_compaction_keeps_terminal_tool_results_paired(make_runtime, monkeypatch, recovery):
    first_model = ScriptedModel([{"tools": [("ask", {"question": "Which observation?"})]}])
    first = make_runtime({"Opening question.": first_model})
    try:
        sid = send(first, "Opening question.", msg_id="parent")["session"]
        first.run_turn(sid, first.store.next_queued(sid))
        path = first.read_log(sid).path
        assert first.store.open_ask(sid) is not None
        if recovery == "denied":
            lock = first.session_lock(sid)
            lock.acquire()
            try:
                log = first.log(sid, lock)
                parent, = first.store.rows(sid)
                pending = log.unfinished_turn()
                first.turn_runner.deny_resumption(
                    log, parent, pending, ModelAuthorizationError("Fixture authorization denied."),
                    parked=timeline.parked_ask(pending, current_turn=True),
                )
            finally:
                lock.release()
    finally:
        first.stop()
        first.store.close()

    model = ScriptedModel([{"content": answer} for answer in (
        "Second answer.", "Third answer.", "Earlier work handed off.",
    )])
    runtime = make_runtime({"Opening question.": model})
    runtime.services["mcp_servers"].door = None
    if recovery == "damaged":
        with path.open("ab") as stream:
            stream.write(b"damaged after the parked call\n")
    try:
        run_until_idle(runtime)
        for question in ("Second question.", "Third question."):
            assert send(runtime, question, session=sid)["admitted"]
            assert runtime.wait(timeout=3)
        lock = runtime.session_lock(sid)
        lock.acquire()
        try:
            session = runtime.live[sid]
            session.restore(runtime.log(sid, lock))
            branch = session.log.branch()
            assert timeline.dangling_calls(branch) == []
            first_turn, *_ = timeline.turns(branch)
            call, = first_turn["steps"][0]["tool_calls"]
            assert call["tool"] == "ask" and call["closed"] == "unknown"
            body = replay.in_context(branch)
            points = compaction.cut_points(body)
            assert [attribution.delivered_text(body[index].entry) for index in points
                    if attribution.is_turn_input(body[index].entry)] == [
                "Opening question.", "Second question.", "Third question.",
            ]
            latest = points[-1]
            projected = tuple(entry for record in body[latest:] for entry in replay.model_entries(record))
            assert len(projected) == 2 and attribution.delivered_text(projected[0]) == "Third question."
            history = session.entries
            recorded = []
            handoff_call = compaction.handoff_call

            def trace_handoff(session, messages, *args, **kwargs):
                recorded.extend(messages)
                return handoff_call(session, messages, *args, **kwargs)

            monkeypatch.setattr(compaction, "handoff_call", trace_handoff)
            compacted = compaction.compact(
                session, "user", 100_000, session_results_folder(path), limits=session.tool_context["limits"],
            )
            assert tuple(recorded[:-1]) == history[:-len(projected)]
            assert entries.has(recorded[0], "system_prompt") and model.done
            assert [attribution.delivered_text(entry) for entry in recorded
                    if attribution.is_turn_input(entry)] == [
                "Opening question.", "Second question.",
            ]
            reply_index, = [index for index, entry in enumerate(recorded)
                            if tuple(entries.tool_calls(entry))]
            tool_call, = entries.tool_calls(recorded[reply_index])
            assert entries.linked_to(recorded[reply_index + 1], "answers") == entries.call_id(tool_call)
            assert replay.boundary_summary(compacted.entry) == "Earlier work handed off."
            assert_history_valid(session.entries)
        finally:
            lock.release()
    finally:
        runtime.stop()
        runtime.store.close()


def test_damage_after_terminal_record_reuses_the_original_end(make_runtime):
    first = make_runtime({"q": ScriptedModel([])})
    sid = send(first, "q", msg_id="parent")["session"]
    session = first.harness(sid)
    try:
        session.open_turn("q", inbox="parent", source="cli")
        parent, = first.store.rows(sid)
        first.store.begin(parent["arrival"], sid)
        receipt = session.write("turn_end", inbox="parent", answer="The saved result.",
                                outcome="answered", agent_seconds=12)
        first.store.admit_stop("late-stop", sid, "cli", parent)
    finally:
        first.stop()
        first.store.close()

    path = session.log.path
    original = path.read_bytes() + b"damaged suffix\n"
    path.write_bytes(original)
    published = []
    ended_calls = []
    for boot_index in range(2):
        again = make_runtime({})
        again.services["mcp_servers"].door = None
        real_publish = again.publish
        real_turn_ended = again.turn_ended

        def spy_publish(target_sid, event, *, _orig=real_publish):
            if target_sid == sid and "record" in event:
                published.append((boot_index, event["record"].entry.id))
            return _orig(target_sid, event)

        def spy_turn_ended(target_sid, outcome, *args, **kwargs):
            if target_sid == sid:
                ended_calls.append((boot_index, outcome))
            return real_turn_ended(target_sid, outcome, *args, **kwargs)

        again.publish = spy_publish
        again.turn_ended = spy_turn_ended
        try:
            run_until_idle(again)
            assert again.read_branch(sid)[-1] == receipt
            assert path.read_bytes() == original
            assert log_use(path).seconds == 12
            assert again.store.deliveries(sid, ["parent", "late-stop"]) == {
                "parent": "done", "late-stop": "done",
            }
            assert again.store.session(sid)["state"] == "idle"
            assert again.store.query("SELECT * FROM turn_receipts WHERE session = ?", sid) == []
        finally:
            again.stop()
            again.store.close()
    assert published == [(0, receipt.entry.id)]
    assert ended_calls == [(0, "answered")]


@pytest.mark.parametrize("fields, invalid_field", [
    ({"prompt_tokens": 0, "completion_tokens": True}, "completion_tokens"),
    ({"prompt_tokens": 0, "completion_tokens": -1}, "completion_tokens"),
    ({"prompt_tokens": 0, "completion_tokens": 0.5}, "completion_tokens"),
    ({"cached_tokens": False}, "cached_tokens"),
    ({"model_seconds": "slow"}, "model_seconds"),
    ({"price": (1, 2)}, "price"),
    ({"reference_price": (0, True, 2)}, "reference_price"),
])
def test_log_reader_and_writer_reject_the_same_invalid_usage(tmp_path, fields, invalid_field):
    log = Log(tmp_path / "usage.jsonl")
    log.append("session", model="scripted", settings={})
    original = log.path.read_bytes()
    with pytest.raises(ValueError, match=invalid_field):
        log.append("assistant", **fields)
    assert log.path.read_bytes() == original
    invalid = json.loads(encode_record(build_record(2, "assistant", fields=fields)))
    with pytest.raises(ValueError, match=invalid_field):
        timeline.read_record(invalid)


@pytest.mark.parametrize("cut", [
    "before_append", "mid_append", "missing_newline", "before_fsync", "after_fsync",
    "sql_rollback", "after_commit",
])
def test_broken_log_receipt_survives_each_crash_cut(make_runtime, paths, monkeypatch, cut):
    cutoff_at = datetime.now().astimezone().replace(microsecond=0) - timedelta(hours=6)
    started_at = cutoff_at - timedelta(seconds=90)
    model = ScriptedModel([
        {"tools": [("usage", {})]},
        {"tools": [("ask", {"question": "Which observation?"})]},
    ])
    # Each assistant entry records the price in effect at inference.
    with (paths.home / "models.toml").open("a", encoding="utf-8") as models:
        models.write("models.scripted.price = [0.5, 2, 4]\n")
    first = make_runtime({"q": model})
    sid = send(first, "q", msg_id="parent", mode="full")["session"]
    append = Log.append

    def clock(log, kind, /, **fields):
        recorded_at = started_at if kind in ("session", "user") else cutoff_at
        if kind == "session":
            assert tuple(fields["settings"]["price"]) == (0.5, 2, 4)
        if kind == "assistant":
            assert tuple(fields["price"]) == (0.5, 2, 4)
        return append(log, kind, **{**fields, "time": recorded_at.isoformat()})

    try:
        with monkeypatch.context() as setup:
            setup.setattr(Log, "append", clock)
            first.run_turn(sid, first.store.next_queued(sid))
        ask = first.store.open_ask(sid)
        first.store.admit("reply", sid, "user", "cli", {
            "text": "The first.", "reply_to": ask["id"], "handled_as": "reply",
        })
        healthy = send(first, "Healthy", msg_id="healthy")["session"]
        log = first.read_log(sid)
        use = turn_use(log.unfinished_turn(), log.settings_now(), now=cutoff_at.isoformat())
        original = log.path.read_bytes() + b"damaged line after the ask\n"
    finally:
        first.stop()
        first.store.close()

    healthy_model = ScriptedModel([{"content": "Healthy answered."}])
    victim = make_runtime({"Healthy": healthy_model})
    victim.services["mcp_servers"].door = None
    log.path.write_bytes(original)
    raw_id = timeline.repair_receipt_id(sid, "parent")
    append_repair = Log.append_repair
    projected = []
    subagents = victim.services["subagents"]
    rebuild = subagents.rebuild
    publish = victim.publish

    def cut_append(log, data):
        if cut in ("mid_append", "missing_newline", "before_fsync"):
            stop = {"mid_append": len(data) // 2, "missing_newline": -1, "before_fsync": len(data)}
            with log.path.open("ab") as stream:
                stream.write(data[:stop[cut]])
        if cut == "after_fsync":
            append_repair(log, data)
        raise OSError("Fixture cut at the receipt write.")

    def cut_sql(db, session, records):
        rebuild(db, session, records)
        if session == sid and records[-1].entry.id == raw_id:
            projected.append(raw_id)
            raise OSError("Fixture cut while rebuilding inside SQLite.")

    def cut_notification(session, event):
        if (record := event.get("record")) is not None and record.entry.id == raw_id:
            projected.append(raw_id)
            raise OSError("Fixture cut after commit.")
        return publish(session, event)

    try:
        with monkeypatch.context() as crash:
            if cut == "sql_rollback":
                crash.setattr(subagents, "rebuild", cut_sql)
            elif cut == "after_commit":
                crash.setattr(victim, "publish", cut_notification)
            else:
                crash.setattr(Log, "append_repair", cut_append)
            run_until_idle(victim)
        assert victim.store.deliveries(sid, ["parent", "reply"]) == (
            {"parent": "done", "reply": "done"} if cut == "after_commit"
            else {"parent": "delivered", "reply": "queued"}
        )
        assert projected == ([raw_id] if cut in ("sql_rollback", "after_commit") else [])
        assert len(healthy_model.calls) == 1
        assert victim.read_branch(healthy)[-1].entry.get("answer") == "Healthy answered."
        bytes_after_cut = log.path.read_bytes()
    finally:
        victim.stop()
        victim.store.close()

    if cut == "before_fsync":
        adopter = make_runtime({})
        adopter.services["mcp_servers"].door = None
        log_stat = log.path.stat()
        fsync = os.fsync
        attempted = []

        def fail_log_fsync(fd):
            stat = os.fstat(fd)
            if (stat.st_dev, stat.st_ino) == (log_stat.st_dev, log_stat.st_ino):
                attempted.append(fd)
                raise OSError("Fixture adoption could not sync the log.")
            return fsync(fd)

        try:
            with monkeypatch.context() as crash:
                crash.setattr(os, "fsync", fail_log_fsync)
                run_until_idle(adopter)
            assert len(attempted) == 1 and adopter.blocked == {sid}
            assert adopter.store.deliveries(sid, ["parent", "reply"]) == {
                "parent": "delivered", "reply": "queued",
            }
            assert adopter.store.query("SELECT id FROM turn_receipts WHERE session = ?", sid) == []
            assert adopter.store.open_ask(sid)["id"] == ask["id"]
            assert log.path.read_bytes() == bytes_after_cut
        finally:
            adopter.stop()
            adopter.store.close()

    for attempt in range(2):
        again = make_runtime({})
        again.services["mcp_servers"].door = None
        try:
            run_until_idle(again)
            lock = again.session_lock(sid)
            lock.acquire()
            try:
                again.turn_runner.fail_broken_log_turn(again.log(sid, lock))
            finally:
                lock.release()
            physical = []
            raw = log.path.read_bytes()
            assert raw.startswith(original)
            if cut == "missing_newline":
                assert raw == bytes_after_cut + b"\n"
            if cut in ("before_fsync", "after_fsync", "sql_rollback", "after_commit"):
                assert raw == bytes_after_cut
            if attempt == 0:
                repaired_bytes = raw
            else:
                assert raw == repaired_bytes
            for line in raw.split(b"\n")[:-1]:
                try:
                    stored = json.loads(line).get("entry", {})
                except ValueError:
                    continue
                if stored.get("type") == "sessions/turn_end" and stored["fields"]["inbox"] == "parent":
                    physical.append(stored["id"])
            assert physical == [raw_id]
            replayed = again.read_records(sid)
            end, = [r for r in replayed if entries.has(r.entry, "turn_end")]
            turn, = timeline.turns(replayed)
            assert turn["outcome"] == "crashed"
            assert_history_valid(replay.replay(replayed))
            assert end.entry.id == raw_id and end.time == cutoff_at.isoformat()
            assert end.entry.get("agent_seconds") == 90 and log_use(log.path) == use
            assert again.store.query("SELECT id FROM turn_receipts WHERE session = ?", sid) == [
                {"id": raw_id},
            ]
            assert use.dollars > 0 and use.weighted_tokens > 0
            assert again.store.deliveries(sid, ["parent", "reply"]) == {"parent": "done", "reply": "done"}
            cancelled, = again.store.query("SELECT status, closed_at FROM asks WHERE id = ?", ask["id"])
            assert cancelled == {"status": "cancelled", "closed_at": cutoff_at.timestamp()}
            assert again.store.open_ask(sid) is None
            stale = Server(again, paths).answer({
                "message": "session/submit", "id": f"stale-{attempt}", "session": sid,
                "reply_to": ask["id"], "text": "The first.", "source": "cli",
            })
            assert not stale["ok"] and "no longer waits" in stale["error"]
            assert again.read_branch(healthy)[-1].entry.get("answer") == "Healthy answered."
            assert not again.blocked
        finally:
            again.stop()
            again.store.close()


def test_continue_that_cannot_start_keeps_its_delivery(make_runtime, paths, tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    model = ScriptedModel([{"raise": ModelAuthorizationError("Fixture model refused the request.")}])
    runtime = make_runtime({"q": model})
    try:
        sid = send(runtime, "q", msg_id="parent", workspace=str(workspace))["session"]
        runtime.run_turn(sid, runtime.store.next_queued(sid))
        first_turn, = timeline.turns(runtime.read_branch(sid))
        accepted = Server(runtime, paths).answer({
            "message": "session/continue", "session": sid, "id": "continue", "source": "cli",
        })
        assert accepted["ok"], accepted
        workspace.rmdir()
        runtime.run_turn(sid, runtime.store.next_queued(sid))

        records = runtime.read_branch(sid)
        opening, = [r for r in records if attribution.is_turn_input(r.entry)
                    and r.entry.get("inbox") == "continue"]
        assert opening.entry.origin == "system" and opening.entry.get("continue") is True
        assert attribution.interaction(opening)["action"] == "continue"
        assert [r.entry.get("inbox") for r in timeline.rewind_points(records)] == ["parent"]
        assert records[-1].entry.get("inbox") == "continue"
        prior, refused = timeline.turns(records)
        assert prior == first_turn and refused["outcome"] == "failed" and "workspace" in refused["detail"]
        assert len(model.calls) == 1
    finally:
        runtime.stop()
        runtime.store.close()


def test_first_turn_without_its_workspace_writes_an_adoptable_log(make_runtime, tmp_path):
    workspace = tmp_path / "departing-workspace"
    workspace.mkdir()
    model = ScriptedModel([])
    runtime = make_runtime({"Question": model})
    sid = send(runtime, "Question", msg_id="task", workspace=str(workspace))["session"]
    workspace.rmdir()
    runtime.run_turn(sid, runtime.store.next_queued(sid))

    header, opening, end = runtime.read_records(sid)
    assert entries.has(header.entry, "header") and header.log_format == timeline.LOG_FORMAT
    assert header.entry.get("needs_model_settings") is True
    assert opening.entry.get("inbox") == end.entry.get("inbox") == "task"
    assert end.entry.get("outcome") == "failed" and "workspace" in end.entry.get("detail")
    assert model.calls == []

    log = runtime.log(sid)
    original = log.path.read_bytes()
    runtime.store.forget(sid)
    runtime.adopt_logs()
    assert runtime.store.session(sid)["title"] == "Question"
    assert tuple(runtime.read_records(sid)[1:]) == (opening, end)
    assert log.path.read_bytes() == original


def test_attempt_cut_off_before_its_runner_starts_still_counts(make_runtime):
    first = make_runtime({"q": ScriptedModel([bash("true")])})
    sid = send(first, "q")["session"]
    cut_off(first, sid)
    for attempt in range(1, 4):
        runtime = make_runtime({})
        runtime.repair(runtime.store.rows(sid)[0])
        row = runtime.store.rows(sid)[0]
        assert (row["resume_count"], row["status"]) == (attempt, "queued")
    final = make_runtime({})
    run_until_idle(final)
    assert final.store.session(sid)["state"] == "failed"
    assert final.store.rows(sid)[0]["resume_count"] == 3


def test_user_record_before_claim_resumes_without_a_duplicate_user(make_runtime, paths):
    # This recovery test leaves room for the shipped tool descriptions.
    (paths.home / "models.toml").write_text("[ollama]\ncontext_window = 65536\n")
    first = make_runtime({"q": ScriptedModel([])})
    sid = send(first, "q", msg_id="m1")["session"]
    first.harness(sid).open_turn("q", inbox="m1", source="cli")
    second = make_runtime({"q": ScriptedModel([{"content": "done"}])})
    run_until_idle(second)
    records = log_of(paths, sid)
    assert len([r for r in records if attribution.is_turn_input(r.entry)]) == 1
    assert records[-1].entry.get("outcome") == "answered"
    assert second.store.rows(sid)[0]["resume_count"] == 1


def test_completed_new_turn_releases_claim_without_resuming(make_runtime):
    first = make_runtime({"q": ScriptedModel([{"content": "done"}])})
    sid = send(first, "q", msg_id="m1")["session"]
    row = first.store.rows(sid)[0]
    session = first.harness(sid)
    turn = session.open_turn("q", inbox="m1", source="cli")
    first.store.begin(row["arrival"], sid)
    session.run(turn)
    second = make_runtime({})
    run_until_idle(second)
    assert second.store.rows(sid)[0]["status"] == "done"
    assert second.store.rows(sid)[0]["resume_count"] == 0
    assert second.store.session(sid)["state"] == "idle"


@pytest.mark.parametrize("outcome", ["crashed", "cut_off", "failed"])
def test_repair_of_an_ended_failure_leaves_session_failed(make_runtime, outcome):
    first = make_runtime({})
    sid = send(first, "q", msg_id="m1")["session"]
    first.log(sid).append("user", inbox="m1", text="q")
    first.log(sid).append("turn_end", inbox="m1", outcome=outcome)
    second = make_runtime({})
    run_until_idle(second)
    assert second.store.session(sid)["state"] == "failed"
    assert second.store.rows(sid)[0]["status"] == "done"


def test_a_log_write_failure_does_not_release_the_claim(make_runtime, monkeypatch):
    runtime = make_runtime({"q": ScriptedModel([{"content": "done"}])})
    sid = send(runtime, "q")["session"]
    session = runtime.harness(sid)
    append = session.log.append

    def fail(type, **fields):
        if type == "turn_end":
            raise OSError("disk full")
        return append(type, **fields)

    monkeypatch.setattr(session.log, "append", fail)
    with pytest.raises(OSError, match="disk full"):
        runtime.run_turn(sid, runtime.store.rows(sid)[0])
    assert runtime.store.rows(sid)[0]["status"] == "delivered"
    assert runtime.store.session(sid)["state"] == "running"


def test_failed_harness_rebuild_closes_calls_without_duplicating_the_user(
    make_runtime, paths
):
    first = make_runtime({"q": ScriptedModel([bash("true")])})
    sid = send(first, "q", msg_id="m1")["session"]
    cut_off(first, sid)
    # No model for this title: the factory fails before it can build a harness
    second = make_runtime({})
    run_until_idle(second)
    records = log_of(paths, sid)
    assert len([r for r in records if attribution.is_turn_input(r.entry)]) == 1
    assert len(timeline.turns(records)) == 1
    assert records[-1].entry.get("outcome") == "crashed"
    assert "KeyError" in records[-1].entry.get("error")
    assert second.store.rows(sid)[0]["status"] == "done"
    assert second.store.session(sid)["state"] == "failed"
    assert_history_valid(replay.replay(records))


@pytest.mark.parametrize("ask_kind", ["permission", "question"])
def test_zero_byte_log_after_close_ask_preserves_decided_ask(make_runtime, paths, monkeypatch, ask_kind):
    if ask_kind == "permission":
        turn_call = {"tools": [("run_command", {"command": "echo reviewed", "outside_sandbox": True})]}
        reply_fields = {"choice": "yes", "text": "yes"}
        expected_status = "approved"
    else:
        turn_call = {"tools": [("ask", {"question": "Which option?", "options": ["One", "Two"]})]}
        reply_fields = {"choice": "1", "text": "One"}
        expected_status = "answered"

    model = ScriptedModel([turn_call])
    first = make_runtime({"q": model})
    first.services["mcp_servers"].door = None
    try:
        sid = send(first, "q", msg_id="t1", mode="workspace")["session"]
        first.run_turn(sid, first.store.next_queued(sid))
        ask = first.store.open_ask(sid)
        assert ask is not None and ask["turn"] == "t1"
        admitted = Server(first, paths).answer({
            "message": "session/submit", "id": "r1", "session": sid,
            "reply_to": ask["id"], "source": "cli", **reply_fields,
        })
        assert admitted["admitted"], admitted

        def cut_after_close_ask(*_args, **_kwargs):
            first.log(sid).path.write_bytes(b"")
            raise CutOff

        with monkeypatch.context() as cut:
            cut.setattr(first, "finish_turn", cut_after_close_ask)
            with pytest.raises(CutOff):
                first.run_turn(sid, first.store.next_queued(sid))
        # Also verify the case where log_seq was still 0 when close_ask committed.
        first.store.update_session(sid, log_seq=0)
        decided, = first.store.asks_for(sid, turn="t1")
        assert decided["status"] == expected_status
        assert decided["reply"] == "r1" and decided["closed_at"] is not None
        assert first.store.deliveries(sid, ["t1", "r1"]) == {"t1": "delivered", "r1": "done"}
    finally:
        first.states.clear()
        first.stop()
        first.store.close()

    expected_receipt = timeline.repair_receipt_id(sid, "t1")
    for _ in range(2):
        again_model = ScriptedModel([{"content": "Should not rerun."}])
        again = make_runtime({"q": again_model})
        again.services["mcp_servers"].door = None
        try:
            run_until_idle(again)
            records = again.read_records(sid)
            assert timeline.matches_repair_header(records[0], sid)
            assert records[0].entry.get("repair_inbox") == "t1"
            ends = [r for r in records if entries.has(r.entry, "turn_end")]
            assert len(ends) == 1
            assert ends[0].entry.id == expected_receipt
            assert ends[0].entry.get("inbox") == "t1"
            assert ends[0].entry.get("outcome") == "crashed"
            assert again.store.session(sid)["state"] == "failed"
            assert again.store.deliveries(sid, ["t1", "r1"]) == {"t1": "done", "r1": "done"}
            preserved, = again.store.asks_for(sid, turn="t1")
            assert preserved["id"] == decided["id"]
            assert preserved["status"] == expected_status
            assert preserved["reply"] == "r1"
            assert preserved["closed_at"] == decided["closed_at"]
            assert again_model.calls == []
        finally:
            again.stop()
            again.store.close()


def test_zero_byte_log_repair_keeps_nonhuman_owner_despite_human_id_collision(make_runtime):
    from server.turn_runner import terminal_index

    actor = {"kind": "caller", "id": "second", "label": "Second"}
    seed = make_runtime({"Existing": ScriptedModel([{"content": "First turn."}])})
    seed.services["mcp_servers"].door = None
    try:
        sid = send(seed, "Existing", msg_id="same")["session"]
        run_until_idle(seed)
        assert seed.store.inbox_row("same")["status"] == "done"
        seed.store.admit("same", sid, "user", "mcp", {"text": "Second.", "actor": actor},
                         owner_key="caller:second")
        row = seed.store.next_queued(sid)
        seed.store.begin(row["arrival"], sid)
        seed.log(sid).path.write_bytes(b"")
    finally:
        seed.states.clear()
        seed.stop()
        seed.store.close()

    for _ in range(2):
        model = ScriptedModel([{"content": "Must not run."}])
        boot = make_runtime({"Existing": model})
        boot.services["mcp_servers"].door = None
        try:
            run_until_idle(boot)
            records = boot.read_records(sid)
            assert len(records) == 2 and timeline.matches_repair_header(records[0], sid)
            assert records[1].entry.get("actor") == actor
            assert records[1].entry.get("outcome") == "crashed"
            assert terminal_index(records, "same", "caller:second") == 1
            assert terminal_index(records, "same") is None
            for owner in ("", "caller:second"):
                assert boot.store.inbox_row("same", owner_key=owner)["status"] == "done"
            assert model.calls == []
        finally:
            boot.stop()
            boot.store.close()


@pytest.mark.parametrize("owners", [("", "second"), ("first", ""), ("first", "second")])
def test_lost_log_repair_closes_the_correct_callers_ask_after_prior_repair(make_runtime, owners):
    seed = make_runtime({})
    seed.services["mcp_servers"].door = None
    sid = seed.start_session({"title": "Repair", "mode": "workspace", "source": "cli"})
    log = seed.log(sid)
    log.append("session", model="scripted", mode="workspace")
    try:
        for index, caller in enumerate(owners):
            actor = ({"kind": "caller", "id": caller, "label": caller} if caller
                     else attribution.DEFAULT_USER_ACTOR.to_dict())
            owner = f"caller:{caller}" if caller else ""
            seed.store.admit("same", sid, "user", "mcp" if caller else "cli",
                             {"text": "Work", "actor": actor}, owner_key=owner)
            row = seed.store.next_queued(sid)
            seed.store.begin(row["arrival"], sid)
            log.append("user", text="Work", inbox="same", actor=actor)
            if index == 0:
                log.append_repair(b"broken\n")
                seed.rebuild_ahead()
                earlier, = log.read_prefix().repairs
                assert seed.store.inbox_row("same", owner_key=owner)["status"] == "done"
            else:
                ask = log.append("ask", tool="ask", kind="question", command="Which?",
                                 why="", reason="")
                seed.store.park(sid, ask, "same", turn_owner=owner)
                log.path.write_bytes(b"")
    finally:
        seed.states.clear()
        seed.stop()
        seed.store.close()

    repaired = None
    for _ in range(2):
        model = ScriptedModel([])
        boot = make_runtime({"Repair": model})
        boot.services["mcp_servers"].door = None
        try:
            run_until_idle(boot)
            header, terminal = boot.read_records(sid)
            assert timeline.matches_repair_header(header, sid)
            assert timeline.is_terminal_receipt(terminal, sid)
            assert terminal.entry.get("actor") == actor and terminal.entry.get("outcome") == "crashed"
            assert boot.store.open_ask(sid) is None
            closed, = boot.store.asks_for(sid)
            assert closed["id"] == ask.entry.id and closed["turn_owner"] == owner
            assert closed["status"] == "cancelled" and closed["closed_at"] is not None
            assert terminal.entry.id != earlier.entry.id
            assert {row["id"] for row in boot.store.query(
                "SELECT id FROM turn_receipts WHERE session = ?", sid,
            )} == {earlier.entry.id, terminal.entry.id}
            assert all(row["status"] == "done" for row in boot.store.rows(sid))
            assert not boot.blocked and not model.calls
            if repaired is None:
                repaired = log.path.read_bytes()
            assert log.path.read_bytes() == repaired
        finally:
            boot.stop()
            boot.store.close()


def test_zero_byte_established_log_ownership_and_controls(make_runtime, monkeypatch):
    # 1. Established session (log_seq > 0) with active delivered Turn 2 on 0-byte log
    first = make_runtime({"Established": ScriptedModel([{"content": "Turn one."}])})
    first.services["mcp_servers"].door = None
    try:
        sid = send(first, "Established", msg_id="t1")["session"]
        run_until_idle(first)
        assert first.store.session(sid)["log_seq"] > 0
        first.store.admit("t2", sid, "user", "cli", {"text": "Second turn."})
        row = first.store.next_queued(sid)
        first.store.begin(row["arrival"], sid)
        first.log(sid).path.write_bytes(b"")
    finally:
        first.states.clear()
        first.stop()
        first.store.close()

    expected_receipt = timeline.repair_receipt_id(sid, "t2")
    for _ in range(2):
        again_model = ScriptedModel([{"content": "Must not run."}])
        again = make_runtime({"Established": again_model})
        again.services["mcp_servers"].door = None
        try:
            run_until_idle(again)
            records = again.read_records(sid)
            assert timeline.matches_repair_header(records[0], sid)
            assert records[0].entry.get("repair_inbox") == "t2"
            ends = [r for r in records if entries.has(r.entry, "turn_end")]
            assert [r.entry.id for r in ends] == [expected_receipt]
            assert ends[0].entry.get("outcome") == "crashed"
            assert again.store.deliveries(sid, ["t2"]) == {"t2": "done"}
            assert again.store.session(sid)["state"] == "failed"
            assert again_model.calls == []
        finally:
            again.stop()
            again.store.close()

    # 2. Forked subagent with active delivered task on 0-byte log
    parent_seed = make_runtime({"Parent": ScriptedModel([{"content": "Parent ready."}])})
    parent_seed.services["mcp_servers"].door = None
    try:
        parent = send(parent_seed, "Parent", msg_id="p1")["session"]
        run_until_idle(parent_seed)
        with monkeypatch.context() as paused:
            paused.setattr(parent_seed, "wake", lambda *_: None)
            child, problem = parent_seed.services["subagents"].start(
                parent, parent_seed.live[parent], "Inspect files.", {"fork_from": parent}, "Forked child", 1,
            )
        assert problem is None
        saved_fork = json.loads(parent_seed.store.session(child)["forked_from"])
        assert saved_fork["session"] == parent and saved_fork["seq"] > 0
        task = parent_seed.store.next_queued(child)
        parent_seed.store.begin(task["arrival"], child)
        parent_seed.log(child).path.write_bytes(b"")
    finally:
        parent_seed.states.clear()
        parent_seed.stop()
        parent_seed.store.close()

    child_receipt_id = timeline.repair_receipt_id(child, task["id"])
    parent_notice_id = f"subagent:{child}:{child_receipt_id}"
    parent_model = ScriptedModel([{"content": "Acknowledged child crash."}])
    for attempt in range(2):
        child_model = ScriptedModel([{"content": "Must not run."}])
        boot = make_runtime({"Parent": parent_model, "Forked child": child_model})
        boot.services["mcp_servers"].door = None
        try:
            run_until_idle(boot)
            child_records = boot.read_records(child)
            assert timeline.matches_repair_header(child_records[0], child)
            assert child_records[0].entry.get("repair_inbox") == task["id"]
            repaired_fork = entries.thaw(child_records[0].entry.get("forked_from"))
            assert repaired_fork["session"] == parent and repaired_fork["seq"] == 0
            assert repaired_fork["ancestor_cutoffs"][parent] == saved_fork["seq"]
            ends = [r for r in child_records if entries.has(r.entry, "turn_end")]
            assert [r.entry.id for r in ends] == [child_receipt_id]
            assert ends[0].entry.get("outcome") == "crashed"
            assert boot.store.deliveries(child, [task["id"]]) == {task["id"]: "done"}
            assert boot.store.session(child)["state"] == "failed"
            assert boot.store.deliveries(parent, [parent_notice_id]) == {parent_notice_id: "done"}
            assert child_model.calls == []
            assert len(parent_model.calls) == 1
        finally:
            boot.stop()
            boot.store.close()

    # 3. Control: idle established 0-byte log still runs a later fresh queued turn cleanly
    idle_seed = make_runtime({"IdleEst": ScriptedModel([{"content": "First."}])})
    idle_seed.services["mcp_servers"].door = None
    try:
        idle_sid = send(idle_seed, "IdleEst", msg_id="i1")["session"]
        run_until_idle(idle_seed)
        assert idle_seed.store.session(idle_sid)["log_seq"] > 0
        idle_seed.log(idle_sid).path.write_bytes(b"")
        idle_seed.store.admit("i2", idle_sid, "user", "cli", {"text": "Fresh queued turn."})
    finally:
        idle_seed.states.clear()
        idle_seed.stop()
        idle_seed.store.close()

    idle_boot_model = ScriptedModel([{"content": "Fresh answer."}])
    idle_boot = make_runtime({"IdleEst": idle_boot_model})
    idle_boot.services["mcp_servers"].door = None
    try:
        run_until_idle(idle_boot)
        records = idle_boot.read_records(idle_sid)
        assert timeline.matches_repair_header(records[0], idle_sid)
        assert records[0].entry.get("repair_inbox") is None
        assert records[-1].entry.get("inbox") == "i2"
        assert records[-1].entry.get("outcome") == "answered"
        assert records[-1].entry.get("answer") == "Fresh answer."
        assert idle_boot.store.session(idle_sid)["state"] == "idle"
        assert len(idle_boot_model.calls) == 1
    finally:
        idle_boot.stop()
        idle_boot.store.close()

    # 4. Control: brand-new unestablished delivered row on 0-byte log still requeues
    fresh_seed = make_runtime({})
    fresh_seed.services["mcp_servers"].door = None
    try:
        fresh_sid = send(fresh_seed, "BrandNew", msg_id="b1")["session"]
        row = fresh_seed.store.next_queued(fresh_sid)
        fresh_seed.store.begin(row["arrival"], fresh_sid)
        fresh_seed.log(fresh_sid).path.write_bytes(b"")
        assert fresh_seed.store.session(fresh_sid)["log_seq"] == 0
    finally:
        fresh_seed.states.clear()
        fresh_seed.stop()
        fresh_seed.store.close()

    fresh_model = ScriptedModel([{"content": "Requeued answer."}])
    fresh_boot = make_runtime({"BrandNew": fresh_model})
    fresh_boot.services["mcp_servers"].door = None
    try:
        run_until_idle(fresh_boot)
        records = fresh_boot.read_records(fresh_sid)
        assert records[-1].entry.get("inbox") == "b1"
        assert records[-1].entry.get("outcome") == "answered"
        assert records[-1].entry.get("answer") == "Requeued answer."
        assert fresh_boot.store.session(fresh_sid)["state"] == "idle"
        assert len(fresh_model.calls) == 1
    finally:
        fresh_boot.stop()
        fresh_boot.store.close()


def test_malformed_terminal_notice_recovers_cleanly_through_boot_repair(make_runtime):
    seed = make_runtime({})
    seed.services["mcp_servers"].door = None
    try:
        sid = send(seed, "Run turn.", msg_id="m1")["session"]
        row = seed.store.next_queued(sid)
        seed.store.begin(row["arrival"], sid)
        log = seed.log(sid)
        log.append("session", model="scripted", mode="workspace", time="2026-10-26T12:00:00+00:00")
        log.append("user", inbox="m1", source="cli", text="Run turn.", time="2026-10-26T12:00:00+00:00")
        malformed_entry = {
            "type": "sessions/turn_end", "id": "bad-end-1", "origin": "system",
            "created_at": "2026-10-27T12:00:00+00:00",
            "fields": {
                "inbox": "m1", "outcome": "answered", "answer": "Bad.",
                "terminal_notice": {"action": "send"},
            },
        }
        bad_line = {"seq": 3, "entry": malformed_entry}
        with pytest.raises(ValueError, match="malformed terminal_notice snapshot"):
            timeline.read_record(bad_line)
        with log.path.open("ab") as stream:
            stream.write(json.dumps(bad_line).encode("utf-8") + b"\n")
    finally:
        seed.stop()
        seed.states.clear()
        seed.store.close()

    reopened = make_runtime({})
    reopened.services["mcp_servers"].door = None
    try:
        run_until_idle(reopened)
        assert not reopened.blocked
        assert reopened.store.deliveries(sid, ["m1"]) == {"m1": "done"}
        assert reopened.store.session(sid)["state"] == "failed"
        end = reopened.read_branch(sid)[-1].entry
        assert entries.has(end, "turn_end") and end.get("outcome") == "crashed"
        assert end.get("inbox") == "m1"
    finally:
        reopened.stop()
        reopened.store.close()


@pytest.mark.parametrize("line", [b'{"type": "junk"}\n', b'{"type": "session", "format": 10}\n'])
@pytest.mark.parametrize("sealed", [False, True], ids=["unsealed", "sealed"])
def test_boot_settles_current_logs_with_legacy_shaped_mid_log_damage(make_runtime, line, sealed):
    runtime = make_runtime({})
    sid = send(runtime, "Work", msg_id="turn")["session"]
    row = runtime.store.next_queued(sid)
    runtime.store.begin(row["arrival"], sid)
    log = runtime.log(sid)
    header = log.append("session", model="scripted", mode="workspace")
    opening = log.append("user", text="Work", inbox="turn")
    log.append_repair(line)
    if sealed:
        repair.record_failure(log, "turn", "Damaged record")
    else:
        with pytest.raises(DamagedLog):
            runtime.turn_runner.turn_records(log)
    before = log.path.read_bytes()

    runtime.rebuild_ahead()
    assert not runtime.state(sid).blocked
    assert runtime.store.deliveries(sid, ["turn"]) == {"turn": "done"}
    recovered_header, recovered_opening, receipt = log.records()
    assert (recovered_header, recovered_opening) == (header, opening)
    assert receipt.entry.id == timeline.repair_receipt_id(sid, "turn")
    assert receipt.entry.get("outcome") == "crashed"
    assert log.read_prefix().repairs == (receipt,)
    assert log.path.read_bytes() == before + (b"" if sealed else encode_record(receipt))

    actor = {"kind": "caller", "id": "second", "label": "Second"}
    runtime.store.admit("turn", sid, "user", "mcp", {"text": "Next", "actor": actor},
                        owner_key="caller:second")
    second = runtime.store.next_queued(sid)
    runtime.store.begin(second["arrival"], sid)
    next_opening = log.append("user", text="Next", inbox="turn", actor=actor)
    log.append_repair(line)
    damaged = log.path.read_bytes()
    if sealed:
        restored = repair.record_failure(log, "turn", "Second damage")
        assert repair.record_failure(log, "turn", "Repeated repair") == restored
    runtime.stop()
    runtime.store.close()

    for _ in range(2):
        boot = make_runtime({})
        boot.services["mcp_servers"].door = None
        try:
            run_until_idle(boot)
            assert not boot.blocked
            prefix = boot.log(sid).read_prefix()
            assert prefix.invalid_offset is None
            first, second_receipt = prefix.repairs
            assert first == receipt and first.entry.id != second_receipt.entry.id
            assert second_receipt.entry.get("outcome") == "crashed"
            assert list(boot.read_records(sid)) == [header, opening, receipt, next_opening, second_receipt]
            assert log.path.read_bytes() == damaged + encode_record(second_receipt)
            assert {row["id"] for row in boot.store.query(
                "SELECT id FROM turn_receipts WHERE session = ?", sid,
            )} == {first.entry.id, second_receipt.entry.id}
            for owner in ("", "caller:second"):
                assert boot.store.inbox_row("turn", owner_key=owner)["status"] == "done"
        finally:
            boot.stop()
            boot.store.close()


def test_lost_opening_after_a_repaired_turn_does_not_reuse_the_prior_callers_receipt(make_runtime):
    runtime = make_runtime({})
    sid = send(runtime, "First", msg_id="same")["session"]
    first = runtime.store.next_queued(sid)
    runtime.store.begin(first["arrival"], sid)
    log = runtime.log(sid)
    log.append("session", model="scripted", mode="workspace")
    log.append("user", text="First", inbox="same")
    log.append_repair(b"broken\n")
    runtime.rebuild_ahead()
    previous, = log.read_prefix().repairs

    actor = {"kind": "caller", "id": "other", "label": "Other"}
    runtime.store.admit("same", sid, "user", "mcp", {"text": "Second", "actor": actor},
                        owner_key="caller:other")
    row = runtime.store.next_queued(sid)
    runtime.store.begin(row["arrival"], sid)
    runtime.turn_runner.fail_broken_log_turn(log, row, error=OSError("could not write opening"))
    last = log.records()[-1]
    assert last.entry.id != previous.entry.id and last.entry.get("actor") == actor
    assert last.entry.get("outcome") == "crashed" and timeline.is_terminal_receipt(last, sid)
    for owner in ("", "caller:other"):
        assert runtime.store.inbox_row("same", owner_key=owner)["status"] == "done"


@pytest.mark.parametrize("version", [9, 10, 11, 12, timeline.LOG_FORMAT])
def test_boot_respects_the_format_of_a_replacement_header_after_leading_damage(make_runtime, paths, version):
    runtime = make_runtime({})
    sid = send(runtime, "Work", msg_id="turn")["session"]
    row = runtime.store.next_queued(sid)
    runtime.store.begin(row["arrival"], sid)
    log = runtime.log(sid)
    header = build_record(
        1, "session", parent=0, entry_id=timeline.repair_header_id(sid),
        fields={"model": "scripted", "mode": "workspace", "repair_inbox": "turn"},
    )
    opening = json.dumps({**stored_entries.to_line(header), "format": version}).encode() + b"\n"
    original = b'{"format": 10, "entry": {}}\n' + opening
    log.path.write_bytes(original)
    if version == timeline.LOG_FORMAT:
        paths.make()
        with closing(Store(paths.db)):
            assert log.path.read_bytes() == original
    foreign = runtime.log("foreign")
    foreign.path.write_bytes(original)
    with pytest.raises(DamagedLog):
        foreign.records()
    session_before, inbox_before = runtime.store.session(sid), runtime.store.rows(sid)
    locks_before = set(paths.locks.iterdir())

    runtime.rebuild_ahead()

    assert runtime.store.session("foreign") is None
    assert foreign.path.read_bytes() == original and not runtime.session_lock("foreign").path.exists()
    if version == timeline.LOG_FORMAT:
        assert not runtime.state(sid).blocked
        assert runtime.store.deliveries(sid, ["turn"]) == {"turn": "done"}
        recovered, receipt = log.records()
        assert recovered == header and receipt.entry.id == timeline.repair_receipt_id(sid, "turn")
        assert log.path.read_bytes().startswith(original)
    else:
        assert runtime.state(sid).blocked
        assert runtime.store.session(sid) == session_before
        assert runtime.store.rows(sid) == inbox_before
        assert runtime.store.query("SELECT * FROM turn_receipts WHERE session = ?", sid) == []
        assert set(paths.locks.iterdir()) == locks_before
        assert log.path.read_bytes() == original


@pytest.mark.parametrize("version", [*range(1, timeline.LOG_FORMAT), "headerless"], ids=lambda value: str(value))
def test_old_logs_refuse_reads_edits_and_recovery_without_mutation(make_runtime, paths, version):
    runtime = make_runtime({})
    sid = send(runtime, "Queued question", msg_id="original")["session"]
    row, = runtime.store.rows(sid)
    runtime.store.finish(row["arrival"], sid, "idle", 1)
    log = runtime.log(sid)
    if version == "headerless":
        raw = stored_entries.to_line(build_record(1, "user", fields={"text": "Headerless question"}))
        raw.pop("format")
        raw.pop("type")
    elif version < 8:
        raw = {"seq": 1, "type": "session", "format": version}
    else:
        raw = stored_entries.to_line(build_record(1, "session", fields={"mode": "workspace"}))
        raw["format"] = version
    original = json.dumps(raw).encode() + b"\n"
    log.path.write_bytes(original)
    orphan = paths.sessions / "orphan.jsonl"
    orphan.write_bytes(original)
    runtime.adopt_logs()
    assert runtime.store.session("orphan") is None
    row_before, inbox_before = runtime.store.session(sid), runtime.store.rows(sid)
    locks_before = list(paths.locks.iterdir())
    for read in (log.first_record, log.last_record, log.records, log.branch,
                 lambda: runtime.read_records(sid), lambda: runtime.read_branch(sid),
                 lambda: runtime.turn_runner.turn_records(log)):
        with pytest.raises(timeline.OldLog, match="zero update --home"):
            read()
    assert runtime.read_header(sid) is None
    assert runtime.read_verified_records(sid) == ()
    side = entries.root("note", "system", text="A side record")
    for edit in (lambda: runtime.rewind(sid, 2), lambda: runtime.fork(sid),
                 lambda: runtime.fork_finished(sid, "Child", "cli"),
                 lambda: runtime.prepare_side_writer(sid),
                 lambda: runtime.append_side_record(sid, side),
                 lambda: runtime.append_between_turns(sid, "busy", "note", text="side"),
                 lambda: send(runtime, "Later question", session=sid, msg_id="later")):
        runtime.state(sid).blocked = False
        with pytest.raises(Refused, match="older format"):
            edit()
    assert runtime.store.session(sid) == row_before
    assert runtime.store.rows(sid) == inbox_before

    runtime.store.admit("queued", sid, "user", "cli", {"text": "Already queued"})
    queued = runtime.store.next_queued(sid)
    inbox_before = runtime.store.rows(sid)
    runtime.state(sid).blocked = False
    with pytest.raises(timeline.OldLog):
        runtime._run_turn(sid, queued, runtime.session_lock(sid), Control())
    assert runtime.state(sid).blocked
    runtime.state(sid).blocked = False
    runtime.rebuild_ahead()
    assert runtime.state(sid).blocked
    assert runtime.store.session(sid) == row_before
    assert runtime.store.rows(sid) == inbox_before
    assert log.path.read_bytes() == orphan.read_bytes() == original
    assert set(paths.locks.iterdir()) == set(locks_before)
    assert not list(paths.sessions.glob("*.format-*.jsonl"))


def append_duplicate_terminal(log, end, inbox):
    duplicate = build_record(
        log.last_record().seq + 1, replace(end, fields={**end.fields, "inbox": inbox}),
    )
    with log.path.open("ab") as stream:
        stream.write(encode_record(duplicate))
    return duplicate


def test_duplicate_terminal_ids_in_a_repaired_ancestor_leave_descendants_readable(make_runtime, paths):
    runtime = make_runtime({"Root": ScriptedModel([
        {"content": "Root answer."}, {"content": "Ancestor answer."},
    ])})
    root = send(runtime, "Root", msg_id="root")["session"]
    runtime.run_turn(root, runtime.store.next_queued(root))
    ancestor = runtime.fork(root)["session"]["id"]
    send(runtime, "Ancestor turn", session=ancestor, msg_id="ancestor")
    runtime.run_turn(ancestor, runtime.store.next_queued(ancestor))
    descendant = runtime.fork(ancestor)["session"]["id"]

    descendant_log = runtime.log(descendant)
    copied = list(descendant_log.records())
    inherited = copied[1]
    assert entries.has(inherited.entry, "user_message") and inherited.entry.get("interaction")
    fields = dict(inherited.entry.fields)
    del fields["interaction"]
    copied[1] = replace(inherited, entry=replace(inherited.entry, fields=fields))
    descendant_log.path.write_bytes(b"".join(map(encode_record, copied)))

    ancestor_log = runtime.read_log(ancestor)
    header, *records = ancestor_log.records()
    repaired = replace(header, parent=0, entry=replace(
        header.entry, id=timeline.repair_header_id(ancestor),
    ))
    assert timeline.matches_repair_header(repaired, ancestor)
    try:
        ancestor_log.path.write_bytes(
            b"broken header\n" + b"".join(map(encode_record, (repaired, *records))),
        )
        append_duplicate_terminal(ancestor_log, records[-1].entry, "duplicate")
        inbox_before = runtime.store.rows(ancestor)
        with pytest.raises(timeline.DuplicateTerminalId):
            ancestor_log.first_record()
        assert runtime.read_header(ancestor) is None

        server = Server(runtime, paths)
        read = server.answer({"message": "session/read", "session": descendant})
        assert read["ok"], read
        preserved = next(r["entry"] for r in read["records"] if r["entry"]["id"] == inherited.entry.id)
        assert preserved["fields"]["text"] == "Root"
        forked = server.answer({"message": "session/fork", "session": descendant})
        assert forked["ok"], forked
        assert runtime.store.session(forked["session"]["id"])["parent"] == descendant

        with pytest.raises(Refused, match="duplicate terminal record id"):
            send(runtime, "More work", session=ancestor, msg_id="later")
        assert runtime.state(ancestor).blocked
        assert runtime.store.rows(ancestor) == inbox_before
    finally:
        runtime.state(ancestor).clear_harness()
        runtime.stop()
        runtime.store.close()


@pytest.mark.parametrize("entrypoint", [
    "turn", "repair", "reply", "prepare_side_writer", "append_side_record", "append_between_turns",
])
def test_duplicate_terminal_ids_are_refused_before_writing(make_runtime, paths, entrypoint):
    runtime = make_runtime({})
    sid = send(runtime, "Later question", msg_id="later")["session"]
    log = runtime.log(sid)
    log.append("session", model="scripted", mode="workspace")
    log.append("user", text="First question", inbox="first")
    end = entries.root("turn_end", "system", outcome="answered", inbox="first", answer="First answer")
    log.append(end)
    log.append("user", text="Second question", inbox="second")
    last = append_duplicate_terminal(log, end, "second")
    row = runtime.store.next_queued(sid)
    side = entries.root("note", "system", text="Side note")
    side_writes = {
        "prepare_side_writer": lambda: runtime.prepare_side_writer(sid),
        "append_side_record": lambda: runtime.append_side_record(sid, side),
        "append_between_turns": lambda: runtime.append_between_turns(sid, "busy", "note", text="Side note"),
    }
    if entrypoint in side_writes:
        runtime.store.finish(row["arrival"], sid, "idle", last.seq)
    original = log.path.read_bytes()
    row_before, inbox_before = runtime.store.session(sid), runtime.store.rows(sid)
    lock = runtime.session_lock(sid)
    locks_before = set(paths.locks.iterdir())
    if entrypoint == "turn":
        with pytest.raises(timeline.DuplicateTerminalId):
            runtime._run_turn(sid, row, lock, Control())
    elif entrypoint == "repair":
        runtime._repair(row, lock)
    elif entrypoint == "reply":
        with pytest.raises(timeline.DuplicateTerminalId):
            runtime.take_reply(sid, row, None, "first", log, Control())
    else:
        with pytest.raises(Refused, match="duplicate terminal record id"):
            side_writes[entrypoint]()
    assert runtime.state(sid).blocked
    for write in side_writes.values():
        with pytest.raises(Refused, match="blocked"):
            write()
    assert not lock.path.exists() and set(paths.locks.iterdir()) == locks_before
    assert log.path.read_bytes() == original
    assert runtime.store.session(sid) == row_before
    assert runtime.store.rows(sid) == inbox_before
    assert not runtime.store.query("SELECT * FROM turn_receipts WHERE session = ?", sid)


def test_admission_reuses_the_checked_stamp_after_active_appends(make_runtime, monkeypatch):
    model = ScriptedModel([{"content": "First answer."}, {"content": "Second answer."}])
    runtime = make_runtime({"First": model})
    sid = send(runtime, "First", msg_id="first")["session"]
    runtime.run_turn(sid, runtime.store.next_queued(sid))
    state = runtime.state(sid)
    log = state.harness.log
    stamp = log.file_stamp
    stats = []

    def observe_stat():
        found = stamp()
        stats.append(found)
        return found

    def unexpected_read(*args, **kwargs):
        pytest.fail("admission read an already checked log")

    assert state.checked_log_stamp == stamp()
    with monkeypatch.context() as probing:
        probing.setattr(log, "file_stamp", observe_stat)
        probing.setattr(log, "_refresh", unexpected_read)
        probing.setattr(timeline, "check_terminal_ids", unexpected_read)
        for inbox in ("second", "third"):
            assert send(runtime, "More work", session=sid, msg_id=inbox)["admitted"]
    assert stats == [state.checked_log_stamp] * 2

    before = state.checked_log_stamp
    runtime.run_turn(sid, runtime.store.next_queued(sid))
    assert state.checked_log_stamp == stamp() != before
    with monkeypatch.context() as probing:
        probing.setattr(log, "_refresh", unexpected_read)
        assert send(runtime, "More work", session=sid, msg_id="fourth")["admitted"]


def test_append_does_not_verify_a_prefix_rewritten_before_open(make_runtime, monkeypatch):
    runtime = make_runtime({"First": ScriptedModel([{"content": "Saved answer."}])})
    sid = send(runtime, "First", msg_id="first")["session"]
    runtime.run_turn(sid, runtime.store.next_queued(sid))
    state = runtime.state(sid)
    log = state.harness.log
    lock = log.lock
    lock.acquire()
    try:
        log.append("step", step=2, seconds=0)
        checked_stamp = log.checked_stamp
        assert checked_stamp is not None and checked_stamp == state.checked_log_stamp
        file_stamp = log.file_stamp
        stats = []

        def count_stat():
            found = file_stamp()
            stats.append(found)
            return found

        def unexpected_refresh():
            pytest.fail("admission refreshed an unchanged log")

        with monkeypatch.context() as probe:
            probe.setattr(log, "file_stamp", count_stat)
            probe.setattr(log, "_refresh", unexpected_refresh)
            assert send(runtime, "Next", session=sid, msg_id="second")["admitted"]
        assert stats == [checked_stamp]
        inbox_before = runtime.store.rows(sid)

        opening = log.path.read_bytes().partition(b"\n")[0]
        current_tag = f'"format": {timeline.LOG_FORMAT}'.encode()
        older_tag = f'"format": {timeline.LOG_FORMAT - 1}'.encode()
        prefix, version, suffix = opening.rpartition(current_tag)
        assert version
        older_header = prefix + older_tag + suffix
        assert len(older_header) == len(opening) and json.loads(older_header)["format"] == timeline.LOG_FORMAT - 1
        old_stat = log.path.stat()
        append_bytes = log._append_bytes

        def rewrite_before_append(data, *, durable):
            assert log.checked_stamp == checked_stamp
            with log.path.open("r+b") as stream:
                stream.write(older_header)
            os.utime(log.path, ns=(old_stat.st_atime_ns, old_stat.st_mtime_ns))
            return append_bytes(data, durable=durable)

        with monkeypatch.context() as edited:
            edited.setattr(log, "_append_bytes", rewrite_before_append)
            # Let admission be the next reader after the append.
            log.append("step", step=3, seconds=0, notify=False)
        assert log.kept is None and log.checked_stamp is None

        with pytest.raises(Refused, match="older format"):
            send(runtime, "Refuse this", session=sid, msg_id="third")
        with pytest.raises(timeline.OldLog, match="older format"):
            runtime.turn_runner.check_turn_log(sid, log=log, require_whole=True)
        assert state.blocked and state.checked_log_stamp is None
        assert runtime.store.rows(sid) == inbox_before
    finally:
        lock.release()
        state.clear_harness()
        runtime.stop()
        runtime.store.close()


def test_admission_checks_only_new_records_after_an_external_append(make_runtime, monkeypatch):
    model = ScriptedModel([{"content": "Saved answer."}])
    runtime = make_runtime({"First": model})
    sid = send(runtime, "First", msg_id="first")["session"]
    runtime.run_turn(sid, runtime.store.next_queued(sid))
    state = runtime.state(sid)
    log = state.harness.log
    external = Log(log.path).append("step", step=2, seconds=0)
    assert log.file_stamp() != state.checked_log_stamp
    checked = []
    check_terminal_id = timeline.check_terminal_id

    def observe_check(record, *args, **kwargs):
        checked.append(record)
        return check_terminal_id(record, *args, **kwargs)

    monkeypatch.setattr(timeline, "check_terminal_id", observe_check)
    for inbox in ("second", "third"):
        assert send(runtime, "More work", session=sid, msg_id=inbox)["admitted"]
    assert checked == [external]
    assert state.checked_log_stamp == log.file_stamp()


def test_admission_rechecks_a_missing_log_when_it_appears(make_runtime):
    runtime = make_runtime({})
    sid = send(runtime, "First", msg_id="first")["session"]
    assert send(runtime, "Next", session=sid, msg_id="second")["admitted"]
    state = runtime.state(sid)
    assert state.checked_log_stamp is None

    log = runtime.log(sid)
    log.path.write_bytes(b'{"seq": 1, "type": "session", "format": 1}\n')
    with pytest.raises(Refused, match="older format"):
        send(runtime, "Later", session=sid, msg_id="third")
    assert state.blocked and state.checked_log_stamp is None
    assert runtime.store.deliveries(sid, ["third"]) == {}


@pytest.mark.parametrize(("damage", "error_type", "diagnostic"), [
    ("old", timeline.OldLog, "older format"),
    ("future", timeline.NewerLog, "newer ZERO"),
    ("fork", timeline.OldLog, "older format"),
    ("duplicate", timeline.DuplicateTerminalId, "duplicate terminal record id"),
], ids=["older", "newer", "fork", "duplicate"])
def test_submit_refuses_external_edits_after_caching_a_warm_log(
    make_runtime, paths, damage, error_type, diagnostic,
):
    model = ScriptedModel([{"content": "Saved answer."}])
    runtime = make_runtime({"First": model})
    try:
        sid = send(runtime, "First", msg_id="first")["session"]
        runtime.run_turn(sid, runtime.store.next_queued(sid))
        state = runtime.state(sid)
        log = state.harness.log
        assert runtime.read_log(sid) is log
        assert state.checked_log_stamp == log.file_stamp()
        assert log.records()[0].log_format == timeline.LOG_FORMAT
        old_stat = log.path.stat()
        if error_type is timeline.DuplicateTerminalId:
            append_duplicate_terminal(log, log.records()[-1].entry, "duplicate")
        elif damage == "old":
            opening, newline, tail = log.path.read_bytes().partition(b"\n")
            current_tag = f'"format": {timeline.LOG_FORMAT}'.encode()
            older_tag = f'"format": {timeline.LOG_FORMAT - 1}'.encode()
            prefix, version, suffix = opening.rpartition(current_tag)
            assert version
            rewritten = prefix + older_tag + suffix
            assert json.loads(rewritten)["format"] == timeline.LOG_FORMAT - 1 and len(rewritten) == len(opening)
            log.path.write_bytes(rewritten + newline + tail)
            os.utime(log.path, ns=(old_stat.st_atime_ns, old_stat.st_mtime_ns))
            assert log.path.stat().st_ino == old_stat.st_ino
            assert log.path.stat().st_mtime_ns == old_stat.st_mtime_ns
        else:
            opening, newline, tail = log.path.read_bytes().partition(b"\n")
            header = json.loads(opening)
            if error_type is timeline.NewerLog:
                header["format"] = timeline.LOG_FORMAT + 1
            else:
                header["entry"]["fields"]["forked_from"] = {
                    "session": "parent", "seq": 1, "copied_through": 1,
                }
            replacement = log.path.with_suffix(".replacement")
            replacement.write_bytes(json.dumps(header).encode() + newline + tail)
            replacement.replace(log.path)
        original = log.path.read_bytes()
        assert log.file_stamp() != state.checked_log_stamp
        session_before, inbox_before = runtime.store.session(sid), runtime.store.rows(sid)
        locks_before = set(paths.locks.iterdir())

        result = Server(runtime, paths).answer({
            "message": "session/submit", "session": sid, "id": "later", "source": "cli", "text": "More work.",
        })
        assert not result["ok"] and diagnostic in result["error"]
        assert state.blocked and state.checked_log_stamp is None
        for read in (log.records, log.read_prefix):
            with pytest.raises(error_type):
                read()
        assert runtime.read_verified_records(sid) == ()
        assert len(model.calls) == 1 and set(paths.locks.iterdir()) == locks_before
        assert log.path.read_bytes() == original
        assert runtime.store.session(sid) == session_before and runtime.store.rows(sid) == inbox_before
    finally:
        runtime.stop()
        runtime.states.clear()
        runtime.store.close()


@pytest.mark.parametrize("message", ["session/send", "session/submit", "session/continue", "session/compact"])
def test_settled_duplicate_terminal_ids_refuse_new_requests(make_runtime, paths, message):
    model = ScriptedModel([])
    runtime = make_runtime({"Saved turn": model})
    sid = send(runtime, "Saved turn", msg_id="first")["session"]
    log = runtime.log(sid)
    log.append("session", model="scripted", mode="workspace")
    log.append("user", text="First", inbox="first")
    end = entries.root("turn_end", "system", outcome="answered", inbox="first", answer="Answer")
    log.append(end)
    log.append("user", text="Second", inbox="second")
    last = append_duplicate_terminal(log, end, "second")
    runtime.store.finish(runtime.store.next_queued(sid)["arrival"], sid, "idle", last.seq)
    original = log.path.read_bytes()
    session_before, inbox_before = runtime.store.session(sid), runtime.store.rows(sid)
    locks_before = set(paths.locks.iterdir())

    result = Server(runtime, paths).answered({
        "message": message, "session": sid, "id": "later", "source": "cli", "text": "More work.",
    }, protocol=wire_version.PROTOCOL)
    assert result == {"ok": False, "error": f"duplicate terminal record id {end.id!r}"}
    assert runtime.state(sid).blocked
    assert model.calls == []
    assert set(paths.locks.iterdir()) == locks_before
    assert log.path.read_bytes() == original
    assert runtime.store.session(sid) == session_before and runtime.store.rows(sid) == inbox_before


def test_admission_allows_a_terminal_id_inherited_from_a_fork(make_runtime):
    runtime = make_runtime({})
    sid = send(runtime, "At the fork", msg_id="seed")["session"]
    log = runtime.log(sid)
    log.append("session", forked_from={"session": "parent", "seq": 3})
    log.append("user", text="Inherited", inbox="first")
    end = entries.root("turn_end", "system", outcome="answered", inbox="first", answer="Inherited")
    log.append(end)
    log.append("user", text="Local", inbox="local")
    last = log.append(replace(end, fields={**end.fields, "inbox": "local"}))
    runtime.store.finish(runtime.store.next_queued(sid)["arrival"], sid, "idle", last.seq)

    assert send(runtime, "Keep going", session=sid, msg_id="later")["admitted"]
    assert not runtime.state(sid).blocked
    assert runtime.store.next_queued(sid)["id"] == "later"


@pytest.mark.parametrize(("version", "fork", "diagnostic"), [
    (timeline.LOG_FORMAT - 1, None, "older format"),
    (timeline.LOG_FORMAT + 1, None, "newer ZERO"),
    (timeline.LOG_FORMAT, {"session": "parent", "seq": 1, "copied_through": 1}, "older format"),
])
def test_compact_refuses_unopenable_logs_before_its_precheck(make_runtime, paths, version, fork, diagnostic):
    runtime = make_runtime({})
    sid = send(runtime, "Prompt", msg_id="seed")["session"]
    fields = {"forked_from": fork} if fork is not None else {}
    header = build_record(1, "session", fields=fields)
    original = json.dumps({**stored_entries.to_line(header), "format": version}).encode() + b"\n"
    log = runtime.log(sid)
    log.path.write_bytes(original)
    runtime.store.finish(runtime.store.next_queued(sid)["arrival"], sid, "idle", 1)
    session_before, inbox_before = runtime.store.session(sid), runtime.store.rows(sid)

    result = Server(runtime, paths).answer({"message": "session/compact", "session": sid})
    assert not result["ok"] and diagnostic in result["error"]
    assert runtime.state(sid).blocked and not runtime.session_lock(sid).path.exists()
    assert log.path.read_bytes() == original
    assert runtime.store.session(sid) == session_before and runtime.store.rows(sid) == inbox_before


@pytest.mark.parametrize("writer", ["prepare", "side", "between_turns", "rewind", "boot"])
def test_session_writers_recheck_the_log_after_taking_the_lock(make_runtime, monkeypatch, writer):
    runtime = make_runtime({})
    sid = send(runtime, "Start", msg_id="turn")["session"]
    log = runtime.log(sid)
    header = log.append("session", model="scripted", mode="workspace")
    log.append("user", text="Start", inbox="turn")
    log.append("turn_end", outcome="answered", inbox="turn", answer="Saved.")
    runtime.store.finish(runtime.store.next_queued(sid)["arrival"], sid, "idle", header.seq)
    session_before, inbox_before = runtime.store.session(sid), runtime.store.rows(sid)
    replacement = json.dumps({**stored_entries.to_line(header), "format": timeline.LOG_FORMAT - 1}).encode() + b"\n"
    session_lock = type(runtime.session_lock(sid))
    acquire = session_lock.acquire
    acquired = []

    def replace_after_acquire(lock):
        acquire(lock)
        log.path.write_bytes(replacement)
        acquired.append(lock.path)

    monkeypatch.setattr(session_lock, "acquire", replace_after_acquire)
    if writer == "boot":
        runtime.rebuild_ahead()
        assert runtime.state(sid).blocked
    else:
        with pytest.raises(Refused, match="older format"):
            if writer == "prepare":
                runtime.prepare_side_writer(sid)
            elif writer == "side":
                runtime.append_side_record(sid, entries.root("note", "system", text="Side note"))
            elif writer == "between_turns":
                runtime.append_between_turns(sid, "busy", "note", text="Side note")
            else:
                runtime.rewind(sid, 2)
    if writer != "rewind":
        assert runtime.state(sid).blocked
    assert acquired == [runtime.session_lock(sid).path]
    assert log.path.read_bytes() == replacement
    assert runtime.store.session(sid) == session_before and runtime.store.rows(sid) == inbox_before
