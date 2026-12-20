"""Design rule 9: the log is the truth, the database beside it rebuilt from it.

What a session's log says of the kernel's rows (server/rebuild.py), and the
start that rebuilds only the sessions whose log is ahead of the database.
"""

import sqlite3

from core import timeline

from dev.evalkit.scripted import ScriptedModel
from server import rebuild
from server.services import Service
from sessions.log import Log
from test_park import TRAIL, go, park, parking  # noqa: F401
from test_runtime import send

T = "2026-11-12T10:00:00+00:00"


def numbered(rows):
    from helpers import entry_records

    return entry_records([{**r, "seq": n, "time": T} for n, r in enumerate(rows, 1)])


def header():
    return {"type": "session", "format": timeline.LOG_FORMAT, "model": "m",
            "mode": "workspace", "settings": {}, "system_prompt": "s"}


def ask(id, reason=""):
    return {"type": "ask", "ask": id, "step": 1, "call": "c1", "tool": "run_command",
            "command": "touch made", "why": "rule: the call asks first",
            "reason": reason, "about": "It asks first."}


def test_an_answered_turn_is_idle_its_row_done_and_its_end_the_news():
    records = numbered([
        header(),
        {"type": "user", "text": "q", "inbox": "m1", "source": "cli"},
        {"type": "user", "text": "more", "inbox": "m2", "source": "cli",
         "steer": True},
        {"type": "turn_end", "inbox": "m1", "outcome": "answered"},
    ])
    rows = rebuild.kernel_rows(records)
    assert (rows.state, rows.end_seq, rows.log_seq) == ("idle", 4, 4)
    assert rows.inbox == {"m1": "done", "m2": "done"}
    assert rows.asks == []


def test_a_parked_turn_waits_its_ask_open_and_its_row_delivered():
    records = numbered([
        header(),
        {"type": "user", "text": "q", "inbox": "m1", "source": "cli"},
        ask("ask-1", reason="to make it"),
    ])
    rows = rebuild.kernel_rows(records)
    assert rows.state == "waiting" and rows.inbox == {"m1": "delivered"}
    [row] = rows.asks
    assert {k: row[k] for k in ("id", "turn", "status", "reason", "about")} == {
        "id": "ask-1", "turn": "m1", "status": "open", "reason": "to make it",
        "about": "It asks first."}


def test_an_answered_ask_is_closed_by_its_answer():
    records = numbered([
        header(),
        {"type": "user", "text": "q", "inbox": "m1", "source": "cli"},
        ask("ask-1"),
        {"type": "answer", "ask": "ask-1", "yes": False, "inbox": "m2",
         "source": "phone", "text": "no"},
        {"type": "turn_end", "inbox": "m1", "outcome": "declined"},
    ])
    rows = rebuild.kernel_rows(records)
    [row] = rows.asks
    assert (row["status"], row["reply"], row["source"]) == (
        "cancelled", "m2", "phone")
    assert row["closed_at"] is not None
    assert rows.inbox == {"m1": "done", "m2": "done"} and rows.state == "idle"


def test_a_cut_off_turn_runs_and_a_failed_one_fails():
    begun = numbered([
        header(), {"type": "user", "text": "q", "inbox": "m1", "source": "cli"},
    ])
    assert rebuild.kernel_rows(begun).state == "running"
    assert rebuild.kernel_rows(begun).inbox == {"m1": "delivered"}
    failed = numbered([
        header(), {"type": "user", "text": "q", "inbox": "m1", "source": "cli"},
        {"type": "turn_end", "inbox": "m1", "outcome": "crashed"},
    ])
    assert rebuild.kernel_rows(failed).state == "failed"


def test_start_rebuilds_a_session_whose_log_is_ahead(parking, paths):
    # The ask's row and the session's state lost, as a crash between the
    # ask's record and its row would leave them
    runtime = parking({"q": ScriptedModel([TRAIL, {"content": "done"}])})
    sid = park(runtime)
    db = sqlite3.connect(paths.db)
    with db:
        db.execute("DELETE FROM asks")
        db.execute("UPDATE sessions SET state = 'idle', log_seq = 0")
    db.close()
    again = parking({"q": ScriptedModel([{"content": "done"}])})
    go(again)
    assert again.store.session(sid)["state"] == "waiting"
    row = again.store.open_ask(sid)
    assert row is not None and row["about"] == "It asks first."
    last = Log(paths.sessions / f'{sid}.jsonl').records()[-1].seq
    assert again.store.session(sid)["log_seq"] == last
    # And the box's yes runs it as before
    send(again, "yes", session=sid, reply_to=row["id"], choice="yes")
    again.dispatch()
    assert again.wait(timeout=10)
    assert again.store.session(sid)["state"] == "idle"
    assert again.store.query("SELECT status FROM asks") == [
        {"status": "approved"}]


def test_start_leaves_a_session_in_step_alone(make_runtime, monkeypatch):
    runtime = make_runtime({"q": ScriptedModel([{"content": "done"}])})
    sid = send(runtime, "q")["session"]
    go(runtime)
    row = runtime.store.session(sid)
    assert row["log_seq"] == row["end_seq"] > 0
    rebuilt = []
    monkeypatch.setattr(rebuild, "kernel_rows",
                        lambda records: rebuilt.append(records))
    go(make_runtime({"q": ScriptedModel([])}))
    assert rebuilt == []


class Counting(Service):
    """A service whose rows are each session's records, counted."""
    name = "counting"
    schema = ("CREATE TABLE IF NOT EXISTS counted (session TEXT PRIMARY KEY, "
              "records INTEGER)")

    def rebuild(self, db, sid, records):
        db.execute("INSERT OR REPLACE INTO counted VALUES (?, ?)",
                   (sid, len(records)))


def test_a_service_declares_how_its_rows_are_rebuilt(paths, tmp_path):
    import assembly
    from server.main import build_runtime
    from server.runtime import Runtime

    def session(sid, info, log=None, ask=None):
        return assembly.server_session(
            paths, sid, info, log=log, ask=ask,
            client=ScriptedModel([{"content": "done"}]), instructions=None,
            workspace=tmp_path / "workspace", workspace_writes=True)

    first = build_runtime(paths, session, model="scripted")
    sid = send(first, "q")["session"]
    go(first)
    first.store.update_session(sid, log_seq=0)
    second = Runtime(paths, session, ("ask",), services=[Counting()],
                     model="scripted")
    go(second)
    [(counted,)] = [tuple(r.values()) for r in second.store.query(
        "SELECT records FROM counted WHERE session = ?", sid)]
    assert counted == len(Log(paths.sessions / f"{sid}.jsonl").records())


def test_repaired_terminal_keeps_input_owner_and_rewind_resets_end_seq():
    from server.turn_runner import terminal_index

    records = numbered([
        header(),
        {"type": "user", "text": "first", "inbox": "same", "actor": {"kind": "agent", "id": "a"}},
        {"type": "turn_end", "inbox": "same", "outcome": "failed"},
        {"type": "turn_end", "inbox": "same", "outcome": "interrupted",
         "actor": {"kind": "agent", "id": "stopper"}},
        {"type": "user", "text": "second", "inbox": "same", "actor": {"kind": "agent", "id": "b"}},
        {"type": "turn_end", "inbox": "same", "outcome": "answered"},
        {"type": "user", "text": "new", "inbox": "new", "parent": 4},
    ])
    rows = rebuild.kernel_rows(records)
    assert (rows.end_seq, rows.log_seq) == (4, 7)
    assert rows.inbox_scoped == {
        ("agent:a", "same"): "done", ("agent:b", "same"): "done", ("", "new"): "delivered",
    }
    assert terminal_index(records, "same", "agent:a") == 3
    assert terminal_index(records, "same", "agent:b") == 5
    assert terminal_index(records, "same") is None
    repaired = numbered([
        header(),
        {"type": "user", "text": "first", "inbox": "same", "actor": {"kind": "caller", "id": "a"}},
        {"type": "turn_end", "inbox": "same", "outcome": "failed"},
        {"type": "turn_end", "inbox": "same", "outcome": "crashed"},
    ])
    assert terminal_index(repaired, "same", "caller:a") == 3
    assert rebuild.kernel_rows(repaired).inbox_scoped == {("caller:a", "same"): "done"}


def test_standalone_refusal_does_not_borrow_an_earlier_opening_for_the_same_id():
    from server.turn_runner import terminal_index

    records = numbered([
        header(),
        {"type": "user", "text": "earlier", "inbox": "same", "actor": {"kind": "caller", "id": "a"}},
        {"type": "turn_end", "inbox": "same", "outcome": "answered"},
        {"type": "turn_end", "inbox": "same", "outcome": "failed", "detail": "refused",
         "actor": {"kind": "caller", "id": "b"}},
        {"type": "turn_end", "inbox": "same", "outcome": "failed", "detail": "refused"},
    ])
    assert rebuild.kernel_rows(records).inbox_scoped == {
        ("caller:a", "same"): "done", ("caller:b", "same"): "done", ("", "same"): "done",
    }
    assert terminal_index(records, "same", "caller:a") == 2
    assert terminal_index(records, "same", "caller:b") == 3
    assert terminal_index(records, "same") == 4


def test_write_failure_cannot_settle_against_another_callers_end():
    import errno
    from types import SimpleNamespace

    import pytest

    from server.turn_runner import TurnRunner

    records = numbered([
        header(),
        {"type": "user", "text": "first", "inbox": "same", "actor": {"kind": "agent", "id": "a"}},
        {"type": "turn_end", "inbox": "same", "outcome": "answered"},
        {"type": "user", "text": "next", "inbox": "same", "actor": {"kind": "agent", "id": "b"}},
    ])

    def fail(turn):
        raise OSError(errno.ENOSPC, "full")

    session = SimpleNamespace(run=fail, log=SimpleNamespace(branch=lambda: records))
    with pytest.raises(OSError, match="full"):
        TurnRunner(None).finish_turn(
            "session", session, SimpleNamespace(registration_id=None),
            {"id": "same", "owner_key": "agent:b"},
        )
