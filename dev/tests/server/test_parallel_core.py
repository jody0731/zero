"""The parallel core (7.5.2): sessions that each own their state, a log
with no row listed again, ids unique when many are made at once, a delete
that lets go of everything the server kept of its session, and the list
built once for each change."""

import gc
import json
import os
import threading
from concurrent.futures import Future, ThreadPoolExecutor

from core import entries, timeline
from sessions.entries import to_line

import assembly
from dev.evalkit.scripted import ScriptedModel
from server import admission as admission_module
from server import session_actions
from server.watchers import DELETED
from server.rebuild import ADOPTED_SOURCE
from test_runtime import log_of, run_until_idle, send
from components.usage import spend


def answered(text="done"):
    return ScriptedModel([{"content": text}])


def test_many_sessions_made_at_once_each_get_their_own_id_and_answer(
    make_runtime, paths
):
    count = 120
    runtime = make_runtime({f"q{n}": answered(f"a{n}") for n in range(count)})
    runtime.start()
    acks, failures = [], []

    def make(numbers):
        for n in numbers:
            try:
                acks.append(send(runtime, f"q{n}"))
            except Exception as error:
                failures.append(error)

    threads = [threading.Thread(target=make, args=(range(k, count, 12),))
               for k in range(12)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert failures == []
    assert runtime.wait(timeout=60)
    sids = [ack["session"] for ack in acks]
    assert len(set(sids)) == count
    for sid in sids:
        assert entries.has(log_of(paths, sid)[-1].entry, "turn_end")


def test_a_new_session_whose_id_is_taken_takes_another(make_runtime, monkeypatch):
    runtime = make_runtime({"q": answered(), "again": answered()})
    first = send(runtime, "q")["session"]
    run_until_idle(runtime)
    ids = iter([first, "20261113-000000-0000beef"])
    monkeypatch.setattr(admission_module, "new_id", lambda: next(ids))
    second = send(runtime, "again")
    assert second["admitted"] and second["session"] == "20261113-000000-0000beef"
    assert runtime.store.session(first)["title"] == "q"
    assert runtime.store.session(second["session"])["title"] == "again"
    run_until_idle(runtime)


def test_a_log_with_no_row_is_listed_again_from_its_header(make_runtime, paths):
    runtime = make_runtime({"q": answered("first answer")})
    sid = send(runtime, "q")["session"]
    run_until_idle(runtime)
    row = runtime.store.session(sid)
    header = log_of(paths, sid)[0]
    assert header.entry.get("row")["title"] == "q"
    assert header.entry.get("row")["source"] == "cli"
    # The database lost it (a fork cut off between its log and its row)
    runtime.store.forget(sid)
    again = make_runtime({"q": answered()})
    again.start()
    found = again.store.session(sid)
    assert found is not None
    for name in ("title", "source", "model", "mode"):
        assert found[name] == row[name], name
    # What it runs in, as its log says (these tests' sessions run in a
    # folder of their own, whatever the row says)
    assert found["workspace"] == header.entry.get("settings")["workspace"]
    assert found["state"] == "idle" and found["end_seq"] > 0
    assert sid in [s["id"] for s in again.sessions()]


def test_a_log_from_before_its_header_carried_a_row_is_listed_by_its_first_words(
    make_runtime, paths
):
    runtime = make_runtime({"What uses port 8731?": answered()})
    sid = send(runtime, "What uses port 8731?")["session"]
    run_until_idle(runtime)
    records = list(log_of(paths, sid))
    header = to_line(records[0])
    del header["entry"]["fields"]["row"]
    records[0] = timeline.read_record(header)
    (paths.sessions / f"{sid}.jsonl").write_text(
        "".join(json.dumps(to_line(r)) + "\n" for r in records))
    runtime.store.forget(sid)
    # A file in the folder that isn't a session's log stays unlisted, and
    # so does an upgraded log's original kept beside it, which starts as a
    # log does
    (paths.sessions / "notes.jsonl").write_text('{"seq": 1, "type": "note"}\n')
    backup = paths.sessions / f"{sid}.format-3.jsonl"
    backup.write_text("".join(json.dumps(to_line(r)) + "\n" for r in records))
    again = make_runtime({})
    again.start()
    found = again.store.session(sid)
    assert found["title"] == "What uses port 8731?" and found["source"] == "cli"
    assert again.store.session("notes") is None
    assert [s["id"] for s in again.sessions()] == [sid]
    assert ADOPTED_SOURCE != found["source"]


def test_a_delete_lets_go_of_what_the_server_kept_of_its_session(
    make_runtime, paths
):
    runtime = make_runtime({"q": answered()})
    sid = send(runtime, "q")["session"]
    run_until_idle(runtime)
    _, watcher = runtime.subscribe(sid)
    spend.log_use(paths.sessions / f"{sid}.jsonl")
    assert str(paths.sessions / f"{sid}.jsonl") in spend.READERS
    forgotten = []
    runtime.make_session.forget = forgotten.append
    runtime.delete(sid)
    runtime.dispatch(sid)
    # Its watch ends, told why; nothing of it stays in the server
    assert watcher.bye == DELETED
    assert sid not in runtime.states
    assert str(paths.sessions / f"{sid}.jsonl") not in spend.READERS
    assert forgotten == [sid]


def test_a_deleted_sessions_scratch_folder_is_let_go_of(paths, tmp_path):
    import settings

    make = assembly.server_session_maker(paths, lambda: settings.DEFAULTS)
    info = {"model": "ollama/any", "mode": "workspace", "title": "t",
            "workspace": str(tmp_path / "w")}
    folder = make("s1", info).tool_context["sandbox"].private_tmp()
    make.forget("s1")
    # Gone once no harness of it holds it
    gc.collect()
    assert not os.path.isdir(folder)


def test_the_list_is_built_once_for_each_change(make_runtime, monkeypatch):
    runtime = make_runtime({"q": answered(), "r": answered()})
    sid = send(runtime, "q")["session"]
    run_until_idle(runtime)
    built, incremental = [], []
    sessions = runtime.store.sessions
    sessions_by_ids = runtime.store.sessions_by_ids

    def counted():
        built.append(1)
        return sessions()

    def counted_ids(ids):
        incremental.append(list(ids))
        return sessions_by_ids(ids)

    monkeypatch.setattr(runtime.store, "sessions", counted)
    monkeypatch.setattr(runtime.store, "sessions_by_ids", counted_ids)
    first = runtime.sessions()
    assert runtime.sessions() == first and len(built) == 1
    assert incremental == []
    # A reader's copy is its own
    first[0]["title"] = "changed here"
    first[0]["pending"].append("model")
    assert runtime.sessions()[0]["title"] == "q"
    assert runtime.sessions()[0]["pending"] == []
    runtime.rename(sid, "renamed")
    assert runtime.sessions()[0]["title"] == "renamed"
    # Only the changed session was refreshed incrementally; no second full scan
    assert len(built) == 1 and incremental == [[sid]]


def test_concurrent_list_readers_share_a_build(make_runtime, monkeypatch):
    runtime = make_runtime({})
    send(runtime, "q")
    building, release = threading.Event(), threading.Event()
    sessions = runtime.store.sessions
    reads = []

    def paused():
        reads.append(1)
        building.set()
        assert release.wait(5)
        return sessions()

    monkeypatch.setattr(runtime.store, "sessions", paused)
    with ThreadPoolExecutor(max_workers=2) as readers:
        first = readers.submit(runtime.sessions)
        try:
            assert building.wait(5)
            second = readers.submit(runtime.sessions)
            # Let the second reader reach the cache lock while the first builds
            threading.Event().wait(0.1)
            assert reads == [1]
        finally:
            release.set()
        assert first.result(timeout=5) == second.result(timeout=5)
    assert reads == [1]
