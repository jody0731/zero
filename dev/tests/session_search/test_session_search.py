"""Session search (session_search/): what every session's log holds, found
by its words. The index is caught up from the logs at each search and made
again when it can't be read; the three uses (the sessions that match, one
session's records, the records near one) are the tool's and the
`session/search` message's; ZERO finds what an earlier session found."""

import json
import os
import sqlite3
from dataclasses import replace

import pytest

import assembly
from core.prompts import load_prompts
from core import entries, replay, timeline, tools
from dev.evalkit.scripted import ScriptedModel
from helpers import assistant_entry, entry_records
from server.rebuild import unfinished_call_results
from components.session_search import index as index_module
from components.session_search.index import Index, fts_query, searchable
from components.session_search.search import SearchError, find
from components.session_search.service import SessionSearch
from components.session_search.tool import found_text
from sessions import repair
from sessions.entries import build_record, encode_record, fork_header
from sessions.log import DamagedLog, Log, write_copy
from test_runtime import log_of, run_until_idle, send


@pytest.mark.parametrize("rebuild", [False, True])
def test_search_index_uses_wal_normal_after_open_or_rebuild(tmp_path, rebuild):
    path = tmp_path / "search.sqlite"
    if rebuild:
        old = sqlite3.connect(path)
        try:
            old.execute("CREATE TABLE obsolete (name TEXT)")
        finally:
            old.close()
    index = Index(path, lambda sid: ())
    try:
        db = index.open()
        assert db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert db.execute("PRAGMA synchronous").fetchone()[0] == 1
        version = db.execute("PRAGMA user_version").fetchone()[0]
        assert version == index_module.LAYOUT_VERSION
    finally:
        index.close()


def row(sid, title="A session", state="idle", archived=0, workspace="/w"):
    """A session as the server's list holds it."""
    return {"id": sid, "title": title, "workspace": workspace, "state": state,
            "mode": "workspace", "archived": archived, "updated_at": 0.0}


def user(text, **fields):
    return ("user", {"text": text, "source": "cli", **fields})


def reply(content, reasoning=""):
    return ("assistant", {"entry": assistant_entry({
        "content": content, "reasoning_content": reasoning,
    })})


def call(tool, arguments, result):
    return ("tool", {"tool": tool, "arguments": json.dumps(arguments),
                     "result": result})


def write(folder, sid, *records):
    """Records appended to a session's log, as the server writes them."""
    log = Log(folder / f"{sid}.jsonl")
    for kind, fields in records:
        log.append(kind, **fields)
    return log


@pytest.fixture
def home(tmp_path):
    """A folder of logs, the index beside it, and a search over both."""
    logs = tmp_path / "sessions"
    logs.mkdir()

    def read_verified_records(sid):
        log = Log(logs / f"{sid}.jsonl")
        try:
            return log.records()
        except DamagedLog:
            return log.read_prefix().records

    class Home:
        index = Index(tmp_path / "session_search.sqlite", read_verified_records)
        folder = logs
        sessions = []

        def find(self, **request):
            return find(self.index, self.sessions, logs, **request)

    yield Home()
    Home.index.close()


# ------------------------------------------------------- what is searched


def test_what_was_said_and_done_is_searched_not_thinking_or_notes():
    def search(record):
        [record] = entry_records([record])
        return searchable(record)

    assert search({"type": "user", "text": "hi", "source": "cli"}) == (
        "user", "", "hi")
    assert search({"type": "user", "text": "done", "source": "job"}) == (
        "notice", "job", "done")
    assert search({"type": "answer", "text": "yes, go"}) == (
        "user", "", "yes, go")
    assert search({"type": "assistant", "message": {
        "content": "It is 8731.", "reasoning_content": "maybe 9000"}}) == (
        "reply", "", "It is 8731.")
    # A step that only calls tools has no words of its own
    assert search({"type": "assistant", "message": {"content": ""}}) is None
    found = search({"type": "tool", "tool": "run_command",
                    "arguments": '{"command": "ss -ltn"}',
                    "result": "LISTEN 0 4096 *:8731"})
    assert found == ("call", "run_command", "run_command ss -ltn\nLISTEN 0 4096 *:8731")
    # The search's own calls repeat what other records hold
    assert search({"type": "tool", "tool": "search_sessions",
                   "arguments": '{"query": "port"}',
                   "result": "1 session has records with «port»"}) is None
    # Arguments that aren't JSON stay as given
    assert search({"type": "tool", "tool": "x", "arguments": "{bad",
                   "result": "r"})[2] == "x {bad\nr"
    assert search({"type": "compaction", "summary": "## Done\n- x"}) == (
        "handoff", "", "## Done\n- x")
    for kind in ("session", "note", "step", "turn_end", "system", "switch",
                 "ask", "retry"):
        assert search({"type": kind, "system_prompt": "words", "text": "words"}) is None


def test_incremental_and_rebuilt_search_follow_verified_spans_and_call_ids(home):
    sid = "repair-search"
    home.sessions.append(row(sid))
    log = write(home.folder, sid, ("session", {"system_prompt": "System prompt."}),
                user("Keep the original request.", inbox="parent"))
    calls = tuple(entries.make("tool_call", id=identity, fields={
        "call_id": identity, "name": "read_file", "arguments": json.dumps({"path": f"{name}.txt"}),
    }) for identity, name in (("call-first", "quartz"), ("call-second", "granite")))
    assistant = log.append("assistant", step=1, entries=calls)
    assert home.find(session=sid, query="original")["record_count"] == 1
    pending = log.unfinished_turn()
    discarded = encode_record(build_record(assistant.seq + 1, "user", fields={"text": "Discarded quartz."}))
    with log.path.open("ab") as stream:
        stream.write(b"invalid log record\n" + discarded)
    assert home.find(session=sid, query="discarded")["record_count"] == 0
    receipt = repair.record_failure(log, "parent", None, ending={
        "outcome": "crashed", "entries": unfinished_call_results(pending, pending[-1].time),
    })
    followup = log.append("user", text="Keep the followup request.", inbox="follow-up")
    conversation = replay.replay(log.branch())
    assert [entries.linked_to(entry, "answers") for entry in conversation if entries.has(entry, "tool_result")] == [
        "call-first", "call-second",
    ]
    assert all("Discarded" not in (entries.project(entry) or "") for entry in conversation)
    assert timeline.dangling_calls(log.branch()) == []

    for cold in (False, True):
        if cold:
            home.index.open().execute(f"PRAGMA user_version = {index_module.LAYOUT_VERSION - 1}")
            home.index.close()
        assert home.find(session=sid, query="discarded")["record_count"] == 0
        found = home.find(session=sid, query="quartz OR granite")
        assert found["record_count"] == 2
        assert {(hit["seq"], hit["call_id"]) for hit in found["records"]} == {
            (receipt.seq, "call-first"), (receipt.seq, "call-second"),
        }
        later, = home.find(session=sid, query="followup")["records"]
        assert later["seq"] == followup.seq
        around = home.find(session=sid, around=receipt.seq, count=5)["records"]
        assert [item.get("call_id") for item in around] == [None, "call-first", "call-second", None]
        assert [item["text"] for item in around if item["kind"] == "user"] == [
            "Keep the original request.", "Keep the followup request.",
        ]
        assert home.index.open().execute("PRAGMA user_version").fetchone()[0] == index_module.LAYOUT_VERSION


def test_around_a_nested_result_includes_every_child_at_that_sequence(home):
    sid = "nested-results"
    home.sessions.append(row(sid))
    log = write(home.folder, sid, ("session", {"system_prompt": "System prompt."}))
    calls = tuple(entries.make("tool_call", id=identity, fields={
        "call_id": identity, "name": "read_file", "arguments": json.dumps({"path": name}),
    }) for identity, name in (("call-1", "quartz"), ("call-2", "granite"), ("call-3", "malachite")))
    before = log.append("assistant", step=1, entries=(entries.make("text", fields={
        "text": "Three files.",
    }), *calls))
    assert home.find(session=sid, query="three")["record_count"] == 1
    log.append("step", step=1, seconds=0.1)
    log.append("retry", step=1, retry=1, delay=0.1)
    log.append("turn_end", outcome="crashed", entries=unfinished_call_results((before,), before.time))
    log.append("note", text="After the cut.")
    log.append("turn_end", outcome="crashed")
    log.append("user", text="Follow up.", inbox="follow-up")

    for cold in (False, True):
        if cold:
            home.index.open().execute("PRAGMA user_version = 4")
            home.index.close()
        hit, = home.find(session=sid, query="malachite")["records"]
        assert hit["seq"] == 5 and hit["call_id"] == "call-3"
        around = home.find(session=sid, around=hit["seq"], count=1)["records"]
        assert [(item["seq"], item.get("call_id")) for item in around] == [
            (2, None), (5, "call-1"), (5, "call-2"), (5, "call-3"), (8, None),
        ]

    original = log.records()
    for child, cutoff in (("sibling", 8), ("asking", 5)):
        fork = {"session": sid, "seq": cutoff}
        head = fork_header(original[0], original[cutoff - 1].entry, fork, {})
        write_copy(home.folder / f"{child}.jsonl", [head, *original[1:cutoff]])
        home.sessions.append({**row(child), "parent": sid})
    around = home.find(asking="asking", session="sibling", around=5, count=4, recover_discarded=False)
    assert [(item["seq"], item.get("call_id")) for item in around["records"]] == [
        (2, None), (5, "call-1"), (5, "call-2"), (5, "call-3"),
    ]


def test_a_query_quotes_each_word_and_keeps_fts5s_own_grammar():
    assert fts_query("nginx port") == '"nginx" "port"'
    assert fts_query('"listen on" 8731') == '"listen on" "8731"'
    assert fts_query("conf* OR yaml") == '"conf"* OR "yaml"'
    assert fts_query("a NOT b") == '"a" NOT "b"'
    # An operator with no word on a side, and lowercase "or", a word
    assert fts_query("OR a AND AND b NOT") == '"a" AND "b"'
    assert fts_query("cats or dogs") == '"cats" "or" "dogs"'
    assert fts_query('say "hi') == '"say" "hi"'
    assert fts_query("") is None and fts_query("  OR ") is None
    assert fts_query("a OR b a", any_word=True) == '"a" OR "b"'


def test_symbols_that_would_break_fts5s_grammar_find_their_words(home):
    write(home.folder, "s1", call("run_command", {"command": "cat ~/.config/x.conf"},
                                  "key: c++ (v2) -- done; a:b"))
    home.sessions = [row("s1")]
    for query in ("c++", "(v2)", "--", "a:b", "x.conf", "~/.config", "key:",
                  "^", "{}", 'done"'):
        home.find(query=query)
    assert home.find(query="x.conf")["session_count"] == 1
    assert home.find(query="a:b")["session_count"] == 1


# ---------------------------------------------------------------- matching


def test_the_sessions_that_match_come_best_first_with_their_counts(home):
    write(home.folder, "s1", user("What uses port 8731?"),
          call("run_command", {"command": "ss -ltnp"}, "LISTEN *:8731 users:((nginx))"),
          reply("nginx listens on port 8731."))
    write(home.folder, "s2", user("Tidy the disk"),
          reply("Freed 3 GB; port numbers weren't touched."))
    write(home.folder, "s3", user("Another thing entirely"))
    home.sessions = [row("s1", "Port"), row("s2", "Disk"), row("s3", "Other")]
    found = home.find(query="port")
    # The command's output says LISTEN, not port: two of s1's three match
    assert found["session_count"] == 2 and found["record_count"] == 3
    assert [s["id"] for s in found["sessions"]] == ["s1", "s2"]
    s1 = found["sessions"][0]
    assert s1["title"] == "Port" and s1["record_count"] == 2
    assert "«port»" in s1["best"]["snippet"].lower()
    assert "this_session" not in s1
    assert home.find(query="port", count=1)["sessions"][0]["id"] == "s1"
    assert len(home.find(query="port", count=1)["sessions"]) == 1


def test_the_first_look_ranks_the_best_matches_and_counts_the_rest(
    home, monkeypatch
):
    # Thousands of sessions saying a common word: only the best are ranked
    monkeypatch.setattr(index_module, "FIRST_LOOK_RECORDS", 2)
    write(home.folder, "s1", user("port port port"), reply("port"))
    write(home.folder, "s2", user("port and more words about other things"))
    write(home.folder, "s3", user("one port among many other words in a line"))
    home.sessions = [row("s1", "One"), row("s2", "Two"), row("s3", "Three")]
    found = home.find(query="port", count=3)
    # Every match counted, the ranked first
    assert found["session_count"] == 3 and found["record_count"] == 4
    assert found["sessions"][0]["id"] == "s1"
    assert found["sessions"][0]["record_count"] == 2
    # Both of s1's matches fill the first look: the others come after,
    # counted, with no best match to show
    below = found["sessions"][1:]
    assert {s["id"] for s in below} == {"s2", "s3"}
    assert all(s["best"] is None and s["record_count"] == 1 for s in below)


def test_the_words_said_rank_before_the_output_they_talk_about(home):
    # Seen in real searches: a command whose output says the word again and
    # again came before the reply that answered
    output = "\n".join(f"/var/crash/report-{n}.crash" for n in range(6))
    write(home.folder, "s1", user("Did this machine crash last week?"),
          call("run_command", {"command": "ls /var/crash"}, output),
          reply("Yes: two crash events last week, both of one app."))
    home.sessions = [row("s1", "Crashes")]
    found = home.find(query="crash", session="s1")
    kinds = [hit["kind"] for hit in found["records"]]
    assert kinds.index("call") > kinds.index("reply")
    # The command still counts, at half: found, never left out
    assert found["record_count"] == 3


def test_every_word_must_be_in_one_record_and_or_finds_any(home):
    write(home.folder, "s1", user("the proxy is clash"), reply("its port is 7890"))
    home.sessions = [row("s1")]
    both = home.find(query="proxy clash")
    assert both["matched_by"] == "every word" and both["record_count"] == 1
    assert home.find(query="clash OR 7890")["record_count"] == 2
    assert home.find(query='"port is"')["record_count"] == 1
    assert home.find(query="prox*")["record_count"] == 1
    nothing = home.find(query="wireguard")
    assert nothing["matched_by"] == "every word" and nothing["sessions"] == []


def test_with_no_record_holding_every_word_those_holding_any_come(home):
    # A long query of a model's: no record holds it all
    write(home.folder, "s1", user("the proxy is clash"), reply("its port is 7890"))
    write(home.folder, "s2", reply("nothing to do with it"))
    home.sessions = [row("s1"), row("s2")]
    found = home.find(query="clash proxy port 7890 config file")
    assert found["matched_by"] == "any word"
    assert found["record_count"] == 2 and found["session_count"] == 1
    assert found["sessions"][0]["id"] == "s1"
    within = home.find(query="clash 7890", session="s1")
    assert within["matched_by"] == "any word" and within["record_count"] == 2
    # One phrase has nothing else to fall back to
    phrase = home.find(query='"is port"')
    assert phrase["matched_by"] == "every word" and phrase["record_count"] == 0
    neither = home.find(query="wireguard tailscale")
    assert neither["matched_by"] == "any word" and neither["sessions"] == []


def test_the_session_that_asks_comes_after_the_others(home):
    write(home.folder, "asking", user("what did we find about zebra zebra"))
    write(home.folder, "other", reply("one zebra"))
    home.sessions = [row("asking"), row("other")]
    found = find(home.index, home.sessions, home.folder, query="zebra",
                 asking="asking")
    assert [s["id"] for s in found["sessions"]] == ["other", "asking"]
    assert [s["this_session"] for s in found["sessions"]] == [False, True]


def test_words_match_whole_with_case_and_accents_aside(home):
    write(home.folder, "s1", user("Café Résumé NGINX"), reply("screenshots"))
    home.sessions = [row("s1")]
    assert home.find(query="cafe resume nginx")["record_count"] == 1
    assert home.find(query="shot")["record_count"] == 0
    assert home.find(query="screenshot*")["record_count"] == 1


def test_thinking_is_not_searched(home):
    write(home.folder, "s1", reply("Done.", reasoning="secret plan zebra"))
    home.sessions = [row("s1")]
    assert home.find(query="zebra")["record_count"] == 0


# --------------------------------------------------------- the index's life


def test_a_running_sessions_newest_records_are_found_and_a_half_line_waits(
    home,
):
    log = write(home.folder, "s1", user("first words"))
    home.sessions = [row("s1", state="running")]
    assert home.find(query="first")["record_count"] == 1
    assert home.find(query="second")["record_count"] == 0
    log.append("assistant", entry=assistant_entry({"content": "second words"}))
    assert home.find(query="second")["record_count"] == 1
    # A line still being written waits; its words come once it is whole
    line = encode_record(build_record(3, "user", fields={"text": "third words", "source": "cli"}))
    with log.path.open("ab") as f:
        f.write(line[:20])
    assert home.find(query="third")["record_count"] == 0
    with log.path.open("ab") as f:
        f.write(line[20:])
    assert home.find(query="third")["record_count"] == 1
    # Read once each: nothing found twice
    assert home.find(query="words")["record_count"] == 3


def test_a_log_written_anew_is_read_again_without_doubles(home):
    log = write(home.folder, "s1", user("old words"), reply("more old words"))
    home.sessions = [row("s1")]
    assert home.find(query="old")["record_count"] == 2
    # Replacing a log changes the inode even when the record count stays the same.
    fresh = home.folder / "fresh.jsonl"
    fresh.write_bytes(log.path.read_bytes().replace(b"old", b"new"))
    os.replace(fresh, log.path)
    assert home.find(query="old")["record_count"] == 0
    assert home.find(query="new")["record_count"] == 2


def test_a_deleted_session_leaves_and_a_backup_beside_a_log_is_no_session(home):
    write(home.folder, "s1", user("kept words"))
    write(home.folder, "s2", user("deleted words"))
    # An upgrade's backup sits beside its log
    write(home.folder, "s1.format-2", user("backup words"))
    home.sessions = [row("s1"), row("s2")]
    assert home.find(query="words")["session_count"] == 2
    home.sessions = [row("s1")]
    assert [s["id"] for s in home.find(query="words")["sessions"]] == ["s1"]
    assert home.find(query="backup")["record_count"] == 0
    # A new session listed before its first record is written
    home.sessions = [row("s1"), row("s4")]
    assert home.find(query="kept")["record_count"] == 1


def test_an_index_of_another_layout_or_broken_is_made_again(home, tmp_path):
    write(home.folder, "s1", user("needle"))
    home.sessions = [row("s1")]
    assert home.find(query="needle")["record_count"] == 1
    home.index.close()
    db = sqlite3.connect(home.index.path)
    db.execute("PRAGMA user_version = 99")
    db.commit()
    db.close()
    assert home.find(query="needle")["record_count"] == 1
    home.index.close()
    home.index.path.write_bytes(b"not a database at all" * 100)
    assert home.find(query="needle")["record_count"] == 1
    db = sqlite3.connect(home.index.path)
    assert db.execute("PRAGMA user_version").fetchone()[0] == (
        index_module.LAYOUT_VERSION)
    db.close()


# ------------------------------------------- one session, and near a record


def test_one_sessions_records_and_the_records_near_one(home):
    records = [user(f"step {n} gamma") if n % 2 else reply(f"done {n}")
               for n in range(1, 21)]
    write(home.folder, "20261101-052053-cfdc", *records)
    write(home.folder, "20261102-000000-abcd", user("gamma elsewhere"))
    home.sessions = [row("20261101-052053-cfdc", "Long one"),
                     row("20261102-000000-abcd")]
    found = home.find(query="gamma", session="20261101")
    assert found["session"]["title"] == "Long one"
    assert found["record_count"] == 10 and len(found["records"]) == 10
    assert all(r["kind"] == "user" for r in found["records"])
    assert len(home.find(query="gamma", session="20261101", count=3)["records"]) == 3
    near = home.find(session="20261101-052053-cfdc", around=11)
    assert [r["seq"] for r in near["records"]] == list(range(6, 17))
    assert near["records"][5]["text"] == "step 11 gamma"
    assert (near["earlier_count"], near["later_count"]) == (5, 4)
    # At the start, and past the end
    assert [r["seq"] for r in home.find(session="20261101-05", around=1)[
        "records"]] == list(range(1, 7))
    assert home.find(session="20261101", around=99)["records"][-1]["seq"] == 20
    # A session named alone: its first records
    alone = home.find(session="20261101", count=2)
    assert [r["seq"] for r in alone["records"]] == [1, 2, 3]
    assert alone["earlier_count"] == 0
    # count with around: how many on each side
    assert [r["seq"] for r in home.find(session="20261101", around=11, count=1)[
        "records"]] == [10, 11, 12]


def test_a_session_is_named_by_its_id_or_its_start(home):
    write(home.folder, "20261101-a", user("x"))
    write(home.folder, "20261101-b", user("x"))
    home.sessions = [row("20261101-a"), row("20261101-b")]
    with pytest.raises(SearchError, match="2 sessions"):
        home.find(query="x", session="20261101")
    with pytest.raises(SearchError, match="No session"):
        home.find(query="x", session="2025")
    assert home.find(query="x", session="20261101-b")["record_count"] == 1


@pytest.mark.parametrize("request_, why", [
    ({}, "query says what to find"),
    ({"query": "  OR "}, "no word"),
    ({"around": 3}, "around needs session"),
    ({"query": "x", "count": 0}, "1 or more"),
    ({"query": "x", "count": True}, "whole number"),
    ({"query": 3}, "string"),
])
def test_a_search_that_cant_be_made_says_why(home, request_, why):
    home.sessions = [row("s1")]
    with pytest.raises(SearchError, match=why):
        home.find(**request_)


# ------------------------------------------------------- what ZERO reads


def test_zero_reads_the_sessions_and_the_records_in_words(home):
    write(home.folder, "s1", user("which port?"),
          call("run_command", {"command": "ss -ltn"}, "LISTEN *:8731"))
    write(home.folder, "s2", reply("The port moved."))
    home.sessions = [row("s1", "Port", state="running"),
                     row("s2", "Moved", archived=1)]
    text = found_text(find(home.index, home.sessions, home.folder,
                           query="port", asking="s1"))
    assert text.startswith("2 sessions have records with every word of: port; "
                           "2 records in all. Best first:")
    assert 'Session s1 "Port" (this session, running;' in text
    assert "(idle, archived;" in text
    assert "#1 on " in text and "the user's message:\n   which «port»?" in text
    one = found_text(home.find(query="moved", session="s2"))
    assert one.startswith('1 record in session s2 "Moved" has every word')
    assert "your reply" in one
    near = found_text(home.find(session="s1", around=2))
    assert "LISTEN *:8731" in near and "0 earlier, 0 later" in near
    some = found_text(home.find(query="port moved nginx"))
    assert some.startswith("No record in any session has every word of: port "
                           "moved nginx; these have any of them: 2 sessions, "
                           "2 records in all. Best first:")
    none = found_text(home.find(query="nginx apache"))
    assert none == "No record in any session has any word of: nginx apache."
    only = found_text(home.find(query="moved port nginx", session="s2"))
    assert only.startswith('No record in session s2 "Moved" has every word of: '
                           "moved port nginx; these have any of them: 1 record."
                           " Best first:")


# --------------------------------------------------------- through the server


def search_call(**arguments):
    return {"tools": [("search_sessions", arguments)]}


def tool_results(records, name):
    return [r.entry.get("result") for r in records
            if entries.has(r.entry, "tool_result") and r.entry.get("tool") == name]


def test_zero_finds_what_an_earlier_session_found(make_runtime, paths):
    runtime = make_runtime({
        "Find the port": ScriptedModel([
            {"tools": [("run_command", {"command": "echo listen 8731"})]},
            {"content": "It listens on 8731."},
        ]),
        "Which port was it?": ScriptedModel([
            search_call(query="8731"),
            {"content": "8731, found earlier."},
        ]),
    })
    first = send(runtime, "Find the port")["session"]
    run_until_idle(runtime)
    second = send(runtime, "Which port was it?")["session"]
    assert runtime.wait(timeout=10)
    records = log_of(paths, second)
    [result] = tool_results(records, "search_sessions")
    assert f'Session {first} "Find the port" (idle;' in result
    assert "«8731»" in result
    # Asked about nothing: it needs no permission
    assert not [r for r in records if entries.has(r.entry, "ask")]
    assert records[-1].entry.get("outcome") == "answered"
    assert (paths.state / "session_search.sqlite").exists()


def test_the_message_searches_for_the_user_and_says_why_it_cant(
    make_runtime, paths,
):
    from server.server import Server

    runtime = make_runtime({"Remember zebra": ScriptedModel([
        {"content": "Noted: zebra."},
    ])})
    sid = send(runtime, "Remember zebra")["session"]
    run_until_idle(runtime)
    server = Server(runtime, paths)
    found = server.answer({"message": "session/search", "query": "zebra"})
    assert found["ok"] and [s["id"] for s in found["sessions"]] == [sid]
    assert "this_session" not in found["sessions"][0]
    near = server.answer({"message": "session/search", "session": sid[:12],
                          "around": 1})
    assert [r["text"] for r in near["records"]] == ["Remember zebra",
                                                     "Noted: zebra."]
    refused = server.answer({"message": "session/search", "around": 1})
    assert refused == {"ok": False, "error": "around needs session: the "
                       "session the record is in."}


def test_only_the_human_search_can_recover_rewound_records(make_runtime, paths):
    from server.server import Server

    runtime = make_runtime({"First question": ScriptedModel([
        {"content": "First answer."}, {"content": "Discarded observation."},
    ])})
    runtime.services["mcp_servers"].door = None
    sid = send(runtime, "First question", msg_id="first")["session"]
    run_until_idle(runtime)
    send(runtime, "Try an alternate path", session=sid, msg_id="second")
    run_until_idle(runtime)
    runtime.rewind(sid, runtime.rewind_points(sid)[0]["seq"])
    context = runtime.harness(sid).tool_context
    schema = next(s["function"] for s in tools.schemas(context=context)
                  if s["function"]["name"] == "search_sessions")
    assert "recover_discarded" not in schema["parameters"]["properties"]
    query = {"query": "Discarded observation", "session": sid}
    args, problem = tools.check("search_sessions", json.dumps({**query, "recover_discarded": True}))
    assert args is None and "unknown arguments ['recover_discarded']" in problem
    assert context["search"].find(**query)["records"] == []
    found = Server(runtime, paths).answer({"message": "session/search", **query})
    [hit] = found["records"]
    assert found["ok"] and hit["left_behind"] and "observation" in hit["snippet"]


def test_tool_recovers_an_exact_result_after_compaction_and_fresh(scripted, home, monkeypatch):
    token = "amberquartz73951"

    @tools.tool(load_prompts(__file__), metadata={"permissions": {"needs_permission": lambda args: False}})
    def fixture_value():
        return f"Recorded value [{token}]."

    monkeypatch.setitem(tools.TOOLS, fixture_value.__name__, fixture_value.declared)
    sid = "compacted-session"
    home.sessions = [row(sid)]
    session, _ = scripted([
        {"tools": [(fixture_value.__name__, {})]}, {"content": "Recorded."},
        {"content": "The next task is ready."}, {"content": "Saved a measurement."},
        {"content": "The round is finished."},
    ], log=Log(home.folder / f"{sid}.jsonl"))
    session.tool_context["search"] = SessionSearch(home, sid, None)
    assert session.run_turn("Record a measurement.") == "answered"
    [original] = [r for r in session.log.records() if r.entry.get("tool") == fixture_value.__name__]
    assert session.run_turn("Prepare the next task.") == "answered"
    for fresh, summary in ((False, "Saved a measurement."), (True, "The round is finished.")):
        assert not session.compact("user", fresh=fresh)
        boundary = replay.latest_context_boundary(session.log.branch()).entry
        assert bool(boundary.get("fresh")) is fresh
        assert replay.boundary_summary(boundary) == summary
        assert all(token not in (entries.project(entry) or "") for entry in session.entries)
        match = tools.run("search_sessions", {"query": token, "session": sid}, session.tool_context)
        assert f"Recorded value [«{token}»]." in match.text
        nearby = tools.run("search_sessions", {"session": sid, "around": original.seq}, session.tool_context)
        assert f"Recorded value [{token}]." in nearby.text


def test_the_tool_is_offered_only_where_a_server_hands_it(tmp_path):
    alone = assembly.make_session(
        "scripted", tmp_path / "logs", client=ScriptedModel([]),
        workspace=tmp_path, instructions=None,
    )
    names = [t["function"]["name"]
             for t in tools.schemas(context=alone.tool_context)]
    assert "search_sessions" not in names
    assert tools.run("search_sessions", {"query": "x"}).text == (
        "Not searched: session search isn't available in this session.")
    from components.permissions import approval

    assert approval.crossing_of("search_sessions", {"query": "x"}) is None


def test_the_command_prints_sessions_as_session_list_does_with_each_best(home):
    from apps.cli import commands

    write(home.folder, "s1", user("which port?"), reply("8731 it is"))
    home.sessions = [row("s1", "Port")]
    lines = commands.search_text(home.find(query="port")).splitlines()
    assert lines[0].startswith("s1  idle  workspace  ") and lines[0].endswith(
        "/w  Port  (1 record)")
    assert lines[1].startswith("  #1  ") and lines[1].endswith(
        "you  which «port»?")
    assert commands.search_text(home.find(query="nginx")) == (
        "No record has every word.")
    assert commands.search_text(home.find(query="nginx apache")) == (
        "No record has any of the words.")
    some = commands.search_text(home.find(query="nginx port")).splitlines()
    assert some[0] == "(No record has every word; these have any of them.)"
    assert some[1].startswith("s1  idle")
    near = commands.search_text(home.find(session="s1", around=2))
    assert near.splitlines()[-1] == "8731 it is"
    assert "ZERO" in near.splitlines()[-2]


@pytest.mark.parametrize("mode", ["readOnly", "full"])
def test_it_runs_unasked_in_every_mode(make_runtime, paths, mode):
    runtime = make_runtime({"Look back": ScriptedModel([
        search_call(query="look"), {"content": "Only this one."},
    ])})
    sid = send(runtime, "Look back", mode=mode)["session"]
    run_until_idle(runtime)
    records = log_of(paths, sid)
    [result] = tool_results(records, "search_sessions")
    assert result.startswith("1 session has records with every word of: look")
    assert f'Session {sid} "Look back" (this session, running;' in result
    assert not [r for r in records if entries.has(r.entry, "ask")]
    assert records[-1].entry.get("outcome") == "answered"


# ------------------------------------------------------------ the tree


def test_a_record_on_a_part_a_rewind_left_behind_is_found_and_says_so(home):
    sid = "20261109-100000-aaaa"
    log = write(home.folder, sid, user("first delta"), reply("one"),
                user("second delta"), reply("two"))
    log.append("rewind", parent=2, left_from=3, left_to=4, text="[Rewound]")
    log.append("user", text="third delta", source="cli")
    home.sessions = [row(sid)]
    found = home.find(query="delta", session=sid)
    left = {r["seq"]: r.get("left_behind", False) for r in found["records"]}
    assert left == {1: False, 3: True, 6: False}
    best = home.find(query="second")["sessions"][0]["best"]
    assert best["left_behind"] is True
    near = home.find(session=sid, around=3)
    assert [r.get("left_behind", False) for r in near["records"]] == [
        False, False, True, True, False]
    ordinary = {"asking": sid, "recover_discarded": False}
    assert home.find(query="second", **ordinary)["record_count"] == 0
    assert home.find(query="delta", session=sid, **ordinary)["record_count"] == 2
    visible = home.find(session=sid, around=3, **ordinary)["records"]
    assert all(r["seq"] not in (3, 4) for r in visible)
    visible = home.find(session=sid, around=3, count=1, **ordinary)
    assert [r["seq"] for r in visible["records"]] == [2, 6]
    assert (visible["earlier_count"], visible["later_count"]) == (1, 0)
    assert "#3 on " in found_text(found)
    assert ", on a part a rewind left behind" in found_text(found)


def test_a_forks_copied_records_are_found_in_the_session_it_came_from(home):
    parent = "20261109-100000-aaaa"
    write(home.folder, parent, ("session", {"format": 2, "system_prompt": "s"}),
          user("epsilon first"), reply("one"))
    fork = "20261109-110000-bbbb"
    records = Log(home.folder / f"{parent}.jsonl").records()
    head = fork_header(records[0], records[-1].entry,
                       {"session": parent, "seq": 3}, {})
    write_copy(home.folder / f"{fork}.jsonl", [head, *records[1:]])
    Log(home.folder / f"{fork}.jsonl").append("user", text="epsilon again",
                                              source="cli")
    home.sessions = [row(parent), row(fork)]
    Log(home.folder / f"{parent}.jsonl").append("user", text="discardedword")
    hidden = {"asking": fork, "recover_discarded": False}
    assert home.find(query="discardedword", **hidden)["record_count"] == 0
    matches = home.find(query="discardedword", session=parent, **hidden)
    assert matches["record_count"] == 0
    allowed = home.find(session=parent, around=4, **hidden)["records"]
    assert all(r["seq"] <= 3 for r in allowed)
    assert home.find(query="discardedword", asking=fork, recover_discarded=True)["record_count"] == 0
    assert home.find(query="discardedword")["record_count"] == 1
    found = home.find(query="epsilon")
    counts = {s["id"]: s["record_count"] for s in found["sessions"]}
    assert counts == {parent: 1, fork: 1}
    assert found["sessions"][[s["id"] for s in found["sessions"]].index(fork)][
        "best"]["seq"] == 4


def test_nested_forks_search_only_the_inherited_prefix(home):
    parent, child, grandchild = "parent", "child", "grandchild"
    write(home.folder, parent, ("session", {}), user("keptword"),
          user("removedword"), user("laterword"))
    write(home.folder, child, ("session", {"forked_from": {"session": parent,
                                                           "seq": 3}}))
    write(home.folder, grandchild, ("session", {"forked_from": {"session": child,
                                                                "seq": 2}}))
    home.sessions = [row(sid) for sid in (parent, child, grandchild)]
    ordinary = {"asking": grandchild, "recover_discarded": False}
    assert home.find(query="keptword", **ordinary)["record_count"] == 1
    assert home.find(query="removedword", **ordinary)["record_count"] == 0
    assert home.find(query="laterword", **ordinary)["record_count"] == 0


def test_near_uses_record_origin_for_sibling_fork_copies(home):
    root, sibling, asking = "root", "sibling", "asking"
    log = write(home.folder, root, ("session", {}), *(user(f"Root turn {n}") for n in range(2, 7)))
    records = log.records()
    for sid, cutoff in ((sibling, 6), (asking, 2)):
        header = fork_header(records[0], records[cutoff - 1].entry, {"session": root, "seq": cutoff}, {})
        write_copy(home.folder / f"{sid}.jsonl", [header, *records[1:cutoff]])
    sibling_log = Log(home.folder / f"{sibling}.jsonl")
    sibling_log.append("user", text="Sibling's own turn", source="cli")
    home.sessions = [row(root), {**row(sibling), "parent": root}, {**row(asking), "parent": root}]
    context = {"search": SessionSearch(home, asking, None)}
    arguments = {"session": sibling, "around": 1, "count": 10}
    answer = tools.run("search_sessions", arguments, context).text
    assert "Root turn 2" in answer and "Sibling's own turn" in answer
    assert all(f"Root turn {n}" not in answer for n in range(3, 7))
    for recover in (False, True):
        near = home.find(**arguments, asking=asking, recover_discarded=recover)
        assert [record["seq"] for record in near["records"]] == [2, 7]


def test_sibling_copy_cannot_expose_turn_rewound_before_asking_fork(home):
    root, sibling, asking = "root", "sibling", "asking"
    log = write(home.folder, root, ("session", {}), user("marker inherited"),
                user("marker discarded"), reply("Discarded answer"))
    records = log.records()
    head = fork_header(records[0], records[-1].entry, {"session": root, "seq": 4}, {})
    write_copy(home.folder / f"{sibling}.jsonl", [head, *records[1:]])
    Log(home.folder / f"{sibling}.jsonl").append("user", text="marker sibling", source="cli")

    log.append("rewind", parent=2, left_from=3, left_to=4, text="[Rewound]")
    log.append("user", text="Replacement turn", source="cli")
    branch = log.branch()
    head = fork_header(branch[0], branch[-1].entry, {"session": root, "seq": 6}, {})
    write_copy(home.folder / f"{asking}.jsonl", [head, *branch[1:]])
    home.sessions = [row(root), {**row(sibling), "parent": root}, {**row(asking), "parent": root}]
    ordinary = {"asking": asking, "recover_discarded": False}

    matches = home.find(query="marker", **ordinary)
    assert matches["record_count"] == 2
    assert {session["id"]: session["best"]["seq"] for session in matches["sessions"]} == {root: 2, sibling: 5}
    assert home.find(query="discarded", **ordinary)["record_count"] == 0
    matches = home.find(query="marker", session=sibling, **ordinary)
    assert matches["record_count"] == 1 and [record["seq"] for record in matches["records"]] == [5]
    assert home.find(query="discarded", session=sibling, **ordinary)["record_count"] == 0
    for position in ({}, {"around": 3}):
        found = home.find(session=sibling, count=10, **ordinary, **position)
        assert [record["text"] for record in found["records"]] == ["marker inherited", "marker sibling"]


@pytest.mark.parametrize("recover", (False, True))
def test_search_hides_ancestors_without_cutoffs_from_session_resolution(home, recover):
    root, middle, child, visible = "lineage-root", "middle", "child", "lineage-visible"
    write(home.folder, root, user("rootsecret"))
    write(home.folder, middle, user("middlesecret"))
    write(home.folder, visible, user("visiblemarker"))
    hidden = row(root, title="Private ancestor title")
    home.sessions = [hidden, {**row(middle), "parent": root}, {**row(child), "parent": middle}, row(visible)]
    ordinary = {"asking": child, "recover_discarded": recover}
    assert home.find(query="rootsecret OR middlesecret", **ordinary)["sessions"] == []
    for mode in ({"query": "visiblemarker"}, {}, {"around": 1}):
        assert home.find(session="lineage-", **ordinary, **mode)["session"]["id"] == visible
        for requested in (root, "lineage-ro"):
            with pytest.raises(SearchError) as present:
                home.find(session=requested, **ordinary, **mode)
            home.sessions.remove(hidden)
            with pytest.raises(SearchError) as absent:
                home.find(session=requested, **ordinary, **mode)
            home.sessions.insert(0, hidden)
            assert str(present.value) == str(absent.value) == f"No session's id starts with {requested!r}."
    for mode in ({"query": "rootsecret"}, {}, {"around": 1}):
        human = home.find(session="lineage-ro", asking=None, **mode)
        assert human["session"]["title"] == "Private ancestor title"
        assert [record["seq"] for record in human["records"]] == [1]


@pytest.mark.parametrize("forked", (False, True))
@pytest.mark.parametrize("shared", [True, False])
def test_fresh_agent_reads_only_contacts_within_fork_cutoffs(make_runtime, monkeypatch, forked, shared):
    replies = ["Parent observation."]
    if forked:
        replies.extend(("Parent postforkmarker.", "Fork ownmarker."))
    replies.append("Received.")
    runtime = make_runtime({
        "Parent excerpt": ScriptedModel([{"content": text} for text in replies]),
        "Child task": ScriptedModel([{"content": "Child observation."}]),
    })
    runtime.services["mcp_servers"].door = None
    try:
        root = send(runtime, "Parent excerpt", msg_id="parent")["session"]
        run_until_idle(runtime)
        parent = root
        if forked:
            parent = runtime.fork(root)["session"]["id"]
            send(runtime, "Continue the root", session=root, msg_id="root-later")
            run_until_idle(runtime)
            send(runtime, "Continue the fork", session=parent, msg_id="fork-later")
            run_until_idle(runtime)
        if forked and shared:
            # Reading an inherited excerpt confers no right to share its source.
            rejected, why = runtime.services["subagents"].start(
                parent, runtime.live[parent], "Share source.", "fresh", "Denied", 1,
                contacts=[root],
            )
            assert rejected is None and "outside the available contacts" in why
            runtime.store.update_session(parent, pins=json.dumps({
                "agent": {"owner": "", "contacts": [root]},
            }))
        with monkeypatch.context() as paused:
            paused.setattr(runtime, "wake", lambda *_: None)
            child, problem = runtime.services["subagents"].start(
                parent, runtime.live[parent], "Collect observations.", "fresh", "Child task", 1,
                contacts=[root, parent] if shared else [],
            )
        assert problem is None
        runtime.dispatch()
        run_until_idle(runtime)
        assert runtime.read_header(child) is not None
        assert runtime.store.session(child)["forked_from"] == "{}"
        find = runtime.services["session_search"].find
        grandchild = runtime.fork(child)["session"]["id"]
        for legacy in (False, True):
            if legacy:
                runtime.store.update_session(child, forked_from=None)
            for asking in (child, grandchild):
                for recover in (False, True):
                    options = {"asking": asking, "recover_discarded": recover}
                    if not shared and asking == child:
                        with pytest.raises(SearchError):
                            find(query="Parent excerpt", session=root, **options)
                        with pytest.raises(SearchError):
                            find(session=parent, around=999, **options)
                        assert find(query="postforkmarker", **options)["sessions"] == []
                        assert find(query="excerpt", **options)["sessions"] == []
                        continue
                    [hit] = find(query="Parent excerpt", session=root, **options)["records"]
                    nearby = find(session=root, around=999, count=20, **options)["records"]
                    assert any(r["seq"] == hit["seq"] and r["text"] == "Parent excerpt" for r in nearby)
                    if forked:
                        assert all("postforkmarker" not in r["text"] for r in nearby)
                        assert find(query="postforkmarker missingword", **options)["sessions"] == []
                        [own] = find(query="ownmarker", session=parent, **options)["records"]
                        near_parent = find(session=parent, around=own["seq"], count=1, **options)["records"]
                        assert any(r["text"] == "Fork ownmarker." for r in near_parent)
    finally:
        runtime.stop()
        runtime.store.close()


def test_search_checks_the_ancestor_cutoff_identity_when_its_log_restarts(home):
    parent, child = "parent", "child"
    log = write(home.folder, parent, ("session", {}), user("earlier"), reply("original"))
    branch = log.branch()
    saved = {"session": parent, "seq": branch[-1].seq, "ancestor_cutoffs": {parent: branch[-1].seq},
             "ancestor_cutoff_ids": {parent: branch[-1].entry.id}}
    write_copy(home.folder / f"{child}.jsonl", [fork_header(branch[0], branch[-1].entry, saved, {}), *branch[1:]])
    home.sessions = [row(parent), {**row(child), "parent": parent, "forked_from": json.dumps(saved)}]
    ordinary = {"asking": child, "recover_discarded": False, "session": parent}
    assert home.find(query="earlier", **ordinary)["record_count"] == 1
    log.path.write_bytes(b"damaged ancestor header\n" + log.path.read_bytes().split(b"\n", 1)[1])
    repair.restore_header(log, log.read_prefix(), fields={}, recorded_at=branch[0].time)
    new = log.append("user", source="cli", text="postrepairmarker")
    assert new.seq < saved["seq"]
    with pytest.raises(SearchError, match="No session's id starts with 'parent'"):
        home.find(query="postrepairmarker", **ordinary)
    words = fts_query("postrepairmarker")
    [(_, _, rowid)] = home.index.sessions_matching(words)
    for recover in (False, True):
        assert home.find(query="postrepairmarker missingword", asking=child,
                         recover_discarded=recover)["sessions"] == []
        with pytest.raises(SearchError, match="No session's id starts with 'parent'"):
            home.find(around=new.seq, **{**ordinary, "recover_discarded": recover})
        assert home.index.sessions_matching(words, {parent: 0}, include_discarded=recover) == []
        assert home.index.session_hits(words, parent, 10, 10, {parent: 0}, include_discarded=recover) == (0, [])
        assert home.index.hits(words, [rowid], 10, {parent: 0}, include_discarded=recover) == {}
    assert home.find(query="postrepairmarker")["record_count"] == 1


def test_matched_cutoff_and_index_use_the_same_ancestor_log(home, monkeypatch):
    parent, child = "parent", "child"
    log = write(home.folder, parent, ("session", {}), user("Earlier marker"), reply("Fork boundary"))
    branch = log.branch()
    fork = {"session": parent, "seq": branch[-1].seq}
    header = fork_header(branch[0], branch[-1].entry, fork, {})
    write_copy(home.folder / f"{child}.jsonl", [header, *branch[1:]])
    home.sessions = [row(parent), {**row(child), "parent": parent}]
    catch_up = home.index.catch_up

    def repair_then_index(logs):
        log.path.write_bytes(b"damaged ancestor header\n" + log.path.read_bytes().split(b"\n", 1)[1])
        repair.restore_header(log, log.read_prefix(), fields={}, recorded_at=branch[0].time)
        replacement = log.append("user", source="cli", text="Postrepair marker")
        assert replacement.seq <= fork["seq"]
        catch_up(logs)

    with monkeypatch.context() as patched:
        patched.setattr(home.index, "catch_up", repair_then_index)
        with pytest.raises(SearchError, match="No session's id starts with 'par'"):
            home.find(query="Postrepair", session="par", asking=child, recover_discarded=True)
    assert home.find(query="Postrepair", asking=child, recover_discarded=True)["record_count"] == 0
    assert home.find(query="Postrepair")["record_count"] == 1


def fork_with_shifted_ancestor(folder):
    parent, child = "parent", "child"
    header = {"model": "scripted", "mode": "workspace", "settings": {"network": "on"}}
    log = write(folder, parent, ("session", header),
                user("Initial question."),
                ("turn_end", {"inbox": "initial", "outcome": "answered"}))
    for inbox in ("unstarted-one", "unstarted-two"):
        prefix = log.read_prefix()
        receipt = repair.repair_record(
            prefix, "turn_end", timeline.repair_receipt_id(parent, inbox),
            {"inbox": inbox, "outcome": "crashed"},
        )
        log.append_repair(encode_record(receipt))
    log.append("user", text="Inherited question.", inbox="forked-turn", source="cli")
    kind, fields = reply("An inherited observation.")
    inherited = log.append(kind, **fields)
    point = log.append("turn_end", inbox="forked-turn", outcome="answered", answer="An inherited observation.")
    assert (inherited.seq, point.seq) == (7, 8)
    copied = log.records()
    fork = {"session": parent, "seq": point.seq, "ancestors": [parent], "ancestor_cutoffs": {}}
    header_fork = {**fork, "ancestor_cutoffs": {parent: point.seq},
                   "ancestor_cutoff_ids": {parent: point.entry.id}}
    child_header = fork_header(copied[0], point.entry, header_fork, {})
    child_log = Log(folder / f"{child}.jsonl")
    write_copy(child_log.path, [child_header, *copied[1:]])

    log.path.write_bytes(b"".join(map(encode_record, copied[:3])))
    log.invalidate()
    for receipt in copied[3:5]:
        log.append_repair(b"damaged ancestor bytes\n")
        prefix = log.read_prefix()
        boundary = repair.seal_damage(log, prefix, prefix.terminal)
        log.append(replace(receipt.entry, links=(entries.Link(timeline.LOG_REPAIR, boundary.entry.id),)))
    for record in copied[5:]:
        log.append(record.entry)
    log.append("user", text="Postfork work.", inbox="after-fork", source="cli")

    assert child_log.first_record().entry.get("forked_from")["seq"] == 8
    assert entries.linked_to(child_log.first_record().entry, "forked_from") == point.entry.id
    assert len(log.read_prefix().spans) == 2
    translated = {record.entry.id: record.seq for record in log.records()}
    assert (translated[inherited.entry.id], translated[point.entry.id]) == (9, 10)
    return child_log, point, fork


def test_search_uses_the_fork_point_after_its_ancestor_sequences_shift(home):
    parent, child = "parent", "child"
    _, _, fork = fork_with_shifted_ancestor(home.folder)
    home.sessions = [row(parent), {**row(child), "parent": parent, "forked_from": json.dumps(fork)}]
    ordinary = {"asking": child, "session": parent, "recover_discarded": False}
    [hit] = home.find(query="inherited observation", **ordinary)["records"]
    assert hit["seq"] == 9
    around = home.find(around=hit["seq"], count=1, **ordinary)["records"]
    assert any(record["seq"] == hit["seq"] for record in around)
    assert all(record["seq"] <= 10 for record in around)
    assert home.find(query="Postfork", **ordinary)["record_count"] == 0
    assert home.find(query="Postfork", asking=child, session=parent)["record_count"] == 0
    assert home.find(query="Postfork", session=parent)["record_count"] == 1


def test_grandchild_preserves_parent_cutoff_across_header_repair(
    make_runtime, paths,
):
    parent, child = "parent", "child"
    runtime = make_runtime({})
    runtime.services["mcp_servers"].door = None
    try:
        _, point, fork = fork_with_shifted_ancestor(paths.sessions)

        runtime.store.add_session(parent, {
            "title": "Parent", "source": "cli", "model": "scripted", "mode": "workspace", "network": "on",
            "workspace": str(paths.home),
        })
        runtime.store.add_session(child, {
            "title": "Child", "source": "cli", "model": "scripted", "mode": "workspace", "network": "on",
            "workspace": str(paths.home), "parent": parent, "forked_from": fork,
        })
        grandchild = runtime.fork_finished(
            child, "Grandchild", "cli", pins={"agent": {"owner": "", "contacts": [parent, child]}},
        )
        gc_header = runtime.read_header(grandchild)
        gc_fork = entries.thaw(gc_header.entry.get("forked_from"))
        assert gc_fork["ancestor_cutoff_ids"][parent] == point.entry.id
        assert gc_fork["ancestor_cutoffs"][parent] == 8

        find = runtime.services["session_search"].find
        ordinary = {"asking": grandchild, "session": parent, "recover_discarded": False}
        for repair in (False, True):
            if repair:
                gc_log = runtime.log(grandchild)
                gc_log.path.write_bytes(b"damaged grandchild header\n")
                lock = runtime.session_lock(grandchild)
                lock.acquire()
                try:
                    gc_log.lock = lock
                    runtime.turn_runner.fail_broken_log_turn(gc_log)
                finally:
                    lock.release()
                repaired = runtime.read_header(grandchild)
                assert timeline.matches_repair_header(repaired, grandchild)
                assert entries.thaw(repaired.entry.get("forked_from"))["ancestor_cutoff_ids"][parent] == point.entry.id
            [hit] = find(query="inherited observation", **ordinary)["records"]
            assert hit["seq"] == 9
            around = find(around=hit["seq"], count=1, **ordinary)["records"]
            assert any(record["seq"] == 9 for record in around)
            assert all(record["seq"] <= 10 for record in around)
            assert find(query="Postfork", **ordinary)["record_count"] == 0
            assert find(query="Postfork", asking=grandchild, session=parent)["record_count"] == 0
            assert find(query="Postfork", session=parent)["record_count"] == 1
    finally:
        runtime.stop()
        runtime.store.close()


def test_child_preserves_parent_cutoff_after_its_own_header_repair(
    make_runtime, paths,
):
    parent, child = "parent", "child"
    runtime = make_runtime({})
    runtime.services["mcp_servers"].door = None
    try:
        child_log, point, legacy_fork = fork_with_shifted_ancestor(paths.sessions)

        runtime.store.add_session(parent, {
            "title": "Parent", "source": "cli", "model": "scripted", "mode": "workspace", "network": "on",
            "workspace": str(paths.home),
        })
        runtime.store.add_session(child, {
            "title": "Child", "source": "cli", "model": "scripted", "mode": "workspace", "network": "on",
            "workspace": str(paths.home), "parent": parent, "forked_from": legacy_fork,
        })
        runtime.store.update_session(child, log_seq=point.seq)
        assert "ancestor_cutoff_ids" not in json.loads(runtime.store.session(child)["forked_from"])

        # Boot rebuild enriches the legacy SQLite forked_from row from the converted header.
        runtime.rebuild_ahead()
        enriched = json.loads(runtime.store.session(child)["forked_from"])
        assert enriched["ancestor_cutoff_ids"][parent] == point.entry.id
        assert enriched["seq"] == point.seq

        # Now lose the child's own header and repair from SQLite.
        child_bytes = child_log.path.read_bytes()
        child_log.path.write_bytes(b"damaged child header\n")
        lock = runtime.session_lock(child)
        lock.acquire()
        try:
            child_log.lock = lock
            runtime.turn_runner.fail_broken_log_turn(child_log)
        finally:
            lock.release()
        repaired = runtime.read_header(child)
        assert timeline.matches_repair_header(repaired, child)
        assert entries.thaw(repaired.entry.get("forked_from"))["ancestor_cutoff_ids"][parent] == point.entry.id

        find = runtime.services["session_search"].find
        ordinary = {"asking": child, "session": parent, "recover_discarded": False}
        [hit] = find(query="inherited observation", **ordinary)["records"]
        assert hit["seq"] == 9
        around = find(around=hit["seq"], count=1, **ordinary)["records"]
        assert any(record["seq"] == 9 for record in around)
        assert all(record["seq"] <= 10 for record in around)
        assert find(query="Postfork", **ordinary)["record_count"] == 0
        assert find(query="Postfork", asking=child, session=parent)["record_count"] == 0
        assert find(query="Postfork", session=parent)["record_count"] == 1

        # (a) A legacy fork row whose forked_from field collides with the substring
        # "ancestor_cutoff_ids" still gets enriched on boot.
        colliding = {**legacy_fork, "note": 'literal "ancestor_cutoff_ids" text'}
        runtime.store.update_session(child, forked_from=json.dumps(colliding), log_seq=point.seq)
        # Restore the child log so boot rebuild reads the canonical header.
        child_log.path.write_bytes(child_bytes)
        runtime.rebuild_ahead()
        enriched_colliding = json.loads(runtime.store.session(child)["forked_from"])
        assert enriched_colliding["ancestor_cutoff_ids"][parent] == point.entry.id

        # (b) Multi-generation grandchild with partially populated ancestor_cutoff_ids
        # missing the earlier renumbered ancestor (parent) is enriched per ancestor.
        grandchild = runtime.fork_finished(
            child, "Grandchild", "cli", pins={"agent": {"owner": "", "contacts": [parent, child]}},
        )
        gc_saved = json.loads(runtime.store.session(grandchild)["forked_from"])
        assert gc_saved["ancestor_cutoff_ids"][parent] == point.entry.id
        assert child in gc_saved["ancestor_cutoff_ids"]
        partial_ids = {child: gc_saved["ancestor_cutoff_ids"][child]}
        partial_fork = {**gc_saved, "ancestor_cutoff_ids": partial_ids}
        gc_log = runtime.log(grandchild)
        runtime.store.update_session(
            grandchild, forked_from=json.dumps(partial_fork), log_seq=gc_log.records()[-1].seq,
        )
        runtime.rebuild_ahead()
        merged_gc = json.loads(runtime.store.session(grandchild)["forked_from"])
        assert merged_gc["ancestor_cutoff_ids"][parent] == point.entry.id
        assert merged_gc["ancestor_cutoff_ids"][child] == partial_ids[child]
        assert merged_gc["seq"] == gc_saved["seq"]

        gc_log.path.write_bytes(b"damaged grandchild header\n")
        lock = runtime.session_lock(grandchild)
        lock.acquire()
        try:
            gc_log.lock = lock
            runtime.turn_runner.fail_broken_log_turn(gc_log)
        finally:
            lock.release()
        repaired_gc = runtime.read_header(grandchild)
        assert entries.thaw(repaired_gc.entry.get("forked_from"))["ancestor_cutoff_ids"][parent] == point.entry.id
        gc_ordinary = {"asking": grandchild, "session": parent, "recover_discarded": False}
        [gc_hit] = find(query="inherited observation", **gc_ordinary)["records"]
        assert gc_hit["seq"] == 9
        assert find(query="Postfork", **gc_ordinary)["record_count"] == 0
    finally:
        runtime.stop()
        runtime.store.close()


def test_fork_enrichment_handles_grandparent_in_ancestors_and_avoids_redundant_rebuilds(
    make_runtime, paths, monkeypatch,
):
    from server.store import Store

    parent, child = "parent", "child"
    runtime = make_runtime({})
    runtime.services["mcp_servers"].door = None
    try:
        _, point, legacy_fork = fork_with_shifted_ancestor(paths.sessions)

        runtime.store.add_session(parent, {
            "title": "Parent", "source": "cli", "model": "scripted", "mode": "workspace", "network": "on",
            "workspace": str(paths.home),
        })
        runtime.store.add_session(child, {
            "title": "Child", "source": "cli", "model": "scripted", "mode": "workspace", "network": "on",
            "workspace": str(paths.home), "parent": parent, "forked_from": legacy_fork,
        })
        runtime.rebuild_ahead()
        grandchild = runtime.fork_finished(
            child, "Grandchild", "cli", pins={"agent": {"owner": "", "contacts": [parent, child]}},
        )
        gc_saved = json.loads(runtime.store.session(grandchild)["forked_from"])
        gc_log = runtime.log(grandchild)

        # (a) Grandparent present in `ancestors` and absent from BOTH saved cutoff maps.
        stripped_gc = {
            "session": child,
            "seq": gc_saved["seq"],
            "ancestors": [child, parent],
            "ancestor_cutoffs": {},
            "ancestor_cutoff_ids": {child: gc_saved["ancestor_cutoff_ids"][child]},
        }
        runtime.store.update_session(
            grandchild, forked_from=json.dumps(stripped_gc), log_seq=gc_log.records()[-1].seq,
        )
        runtime.rebuild_ahead()
        merged_gc = json.loads(runtime.store.session(grandchild)["forked_from"])
        assert merged_gc["ancestor_cutoff_ids"][parent] == point.entry.id
        assert merged_gc["ancestor_cutoffs"][parent] == 8

        # Header loss on grandchild still finds seq 9 and excludes Postfork.
        gc_log.path.write_bytes(b"damaged grandchild header\n")
        lock = runtime.session_lock(grandchild)
        lock.acquire()
        try:
            gc_log.lock = lock
            runtime.turn_runner.fail_broken_log_turn(gc_log)
        finally:
            lock.release()
        find = runtime.services["session_search"].find
        gc_ordinary = {"asking": grandchild, "session": parent, "recover_discarded": False}
        [gc_hit] = find(query="inherited observation", **gc_ordinary)["records"]
        assert gc_hit["seq"] == 9
        assert find(query="Postfork", **gc_ordinary)["record_count"] == 0

        # (b) A fork with a numeric cutoff whose header has NO recoverable entry ID performs
        # zero Store.rebuild() on a second settled boot.
        no_id_fork = "no-id-fork"
        numeric_only = {"session": parent, "seq": 4, "ancestors": [parent], "ancestor_cutoffs": {parent: 4}}
        write(paths.sessions, no_id_fork, ("session", {
            "model": "scripted", "mode": "workspace", "forked_from": numeric_only,
        }))
        runtime.store.add_session(no_id_fork, {
            "title": "Numeric Fork", "source": "cli", "model": "scripted", "mode": "workspace", "network": "on",
            "workspace": str(paths.home), "parent": parent, "forked_from": numeric_only,
        })
        runtime.store.update_session(no_id_fork, log_seq=1)
        runtime.rebuild_ahead()

        rebuilds = []
        real_rebuild = Store.rebuild

        def track_rebuild(store, sid, *args, **kwargs):
            rebuilds.append(sid)
            return real_rebuild(store, sid, *args, **kwargs)

        monkeypatch.setattr(Store, "rebuild", track_rebuild)
        runtime.rebuild_ahead()
        assert no_id_fork not in rebuilds
    finally:
        runtime.stop()
        runtime.store.close()


def test_needs_fork_ids_restores_missing_grandparent_numeric_cutoff_from_header(
    make_runtime, paths,
):
    runtime = make_runtime({
        "Parent": ScriptedModel([{"content": "Parent done."}, {"content": "Postfork work."}]),
        "Child": ScriptedModel([{"content": "Child done."}]),
        "Grandchild": ScriptedModel([{"content": "Grandchild done."}]),
    })
    runtime.services["mcp_servers"].door = None
    try:
        parent = send(runtime, "Parent inherited observation", msg_id="p1", title="Parent")["session"]
        run_until_idle(runtime)
        child = runtime.fork_finished(parent, "Child", "cli")
        send(runtime, "Child turn", session=child, msg_id="c1")
        run_until_idle(runtime)
        grandchild = runtime.fork_finished(
            child, "Grandchild", "cli", pins={"agent": {"owner": "", "contacts": [parent, child]}},
        )
        send(runtime, "Grandchild turn", session=grandchild, msg_id="g1")
        run_until_idle(runtime)
        send(runtime, "Postfork secret", session=parent, msg_id="p2")
        run_until_idle(runtime)

        # Retain all ancestor_cutoff_ids, delete ONLY the grandparent numeric cutoff from SQLite.
        row = runtime.store.session(grandchild)
        fork = json.loads(row["forked_from"])
        assert parent in fork["ancestor_cutoff_ids"]
        assert parent in fork["ancestor_cutoffs"]
        fork["ancestor_cutoffs"].pop(parent)
        runtime.store.update_session(grandchild, forked_from=json.dumps(fork))

        runtime.rebuild_ahead()
        enriched = json.loads(runtime.store.session(grandchild)["forked_from"])
        assert parent in enriched["ancestor_cutoffs"]

        # Damage and repair the grandchild header, then verify search still enforces parent cutoff.
        gc_log = runtime.log(grandchild)
        gc_log.path.write_bytes(b"corrupt grandchild header\n")
        gc_log.invalidate()
        lock = runtime.session_lock(grandchild)
        lock.acquire()
        try:
            gc_log.lock = lock
            runtime.turn_runner.fail_broken_log_turn(gc_log)
        finally:
            lock.release()

        find = runtime.services["session_search"].find
        gc_ordinary = {"asking": grandchild, "session": parent, "recover_discarded": False}
        hits = find(query="inherited observation", **gc_ordinary)["records"]
        assert len(hits) == 1
        assert find(query="Postfork secret", **gc_ordinary)["record_count"] == 0
    finally:
        runtime.stop()
        runtime.states.clear()
        runtime.store.close()


def test_a_late_legacy_echo_is_omitted_after_incremental_indexing(home):
    sid = "receipts"
    log = write(home.folder, sid, ("answer", {
        "text": "chosen phrase", "ask": "first", "source": "mcp", "inbox": "a",
        "kind": "question", "yes": False,
    }))
    home.sessions = [row(sid)]
    original, = home.find(session=sid, query="chosen")["records"]
    log.append("user", text="chosen phrase", steer=True, inbox="a", source="mcp")
    log.append("user", text="chosen separately", steer=True, inbox="b", source="web")
    results = home.find(session=sid, query="chosen")["records"]
    assert {r["seq"] for r in results} == {original["seq"], log.last_seq}
    assert original["interaction"] == {
        "sender": "mcp", "action": "answer", "target": {"session": sid, "ask": "first"}}
    around = home.find(session=sid, around=original["seq"])["records"]
    assert [r["interaction"]["action"] for r in around] == ["answer", "steer"]


def test_nested_forks_keep_the_original_question_target(tmp_path):
    from core.attribution import attributed_records

    question = {"type": "ask", "seq": 2, "ask": "one"}
    header = {"type": "session", "seq": 1}
    middle = {**header, "forked_from": {"session": "root", "seq": 2}}
    write_copy(tmp_path / "middle.jsonl", entry_records([middle, question]))
    child = {**header, "forked_from": {"session": "middle", "seq": 4,
                                      "ancestors": ["middle", "root"]}}
    second = {**question, "seq": 3, "ask": "two"}
    third = {**question, "seq": 5, "ask": "three"}
    rows = attributed_records(
        entry_records([child, question, second, third]), "child",
        lambda sid: Log(tmp_path / f"{sid}.jsonl").first_record(),
    )
    targets = [r.entry.get("interaction")["target"]["session"]
               for r in rows if entries.has(r.entry, "ask")]
    assert targets == ["root", "middle", "child"]


def test_unknown_cutoff_child_and_shorter_prefix_grandchild_never_adopt_parents_fork_cutoffs(home):
    from components.session_search.search import parent_cutoffs

    root = write(home.folder, "root", *[("user", {"text": f"turn {n}"}) for n in range(2, 6)])
    root_records = tuple(root.records())
    middle_fork = {"session": "root", "seq": 4, "ancestors": ["root"], "ancestor_cutoffs": {"root": 4}}
    write_copy(home.folder / "middle.jsonl", (
        entry_records([{"type": "session", "seq": 1, "forked_from": middle_fork}])[0],
        *root_records[1:4],
    ))
    listed = {
        "root": row("root"),
        "middle": {**row("middle"), "parent": "root", "forked_from": json.dumps(middle_fork)},
        "unknown_child": {**row("unknown_child"), "parent": "middle", "forked_from": None},
    }
    read = lambda sid: Log(home.folder / f"{sid}.jsonl").records()
    assert parent_cutoffs("unknown_child", listed, read) == {"middle": 0, "root": 0}

    # A headerless intermediate fork must not widen a grandchild's missing grandparent cutoff.
    (home.folder / "middle_no_header.jsonl").write_text("")
    grandchild_fork = {"session": "middle_no_header", "seq": 2}
    write_copy(home.folder / "grandchild.jsonl", (
        entry_records([{"type": "session", "seq": 1, "forked_from": grandchild_fork}])[0],
        *root_records[1:2],
    ))
    listed_gc = {
        "root": row("root"),
        "middle_no_header": {**row("middle_no_header"), "parent": "root",
                             "forked_from": json.dumps(middle_fork)},
        "grandchild": {**row("grandchild"), "parent": "middle_no_header",
                       "forked_from": json.dumps(grandchild_fork)},
    }
    assert parent_cutoffs("grandchild", listed_gc, read) == {"middle_no_header": 2, "root": 0}

    # A fork of a handoff still inherits the handoff's ancestor fork cutoff.
    handoff = write(home.folder, "handoff", ("user", {"text": "handoff work"}),
                    ("user", {"text": "handoff step 2"}))
    handoff_records = tuple(handoff.records())
    fork_of_handoff = {"session": "handoff", "seq": 2}
    write_copy(home.folder / "fork_of_handoff.jsonl", (
        entry_records([{"type": "session", "seq": 1, "forked_from": fork_of_handoff}])[0],
        handoff_records[-1],
    ))
    listed_ho = {
        "root": row("root"),
        "middle": {**row("middle"), "parent": "root", "forked_from": json.dumps(middle_fork)},
        "handoff": {**row("handoff"), "parent": "middle", "forked_from": "{}"},
        "fork_of_handoff": {**row("fork_of_handoff"), "parent": "handoff",
                            "forked_from": json.dumps(fork_of_handoff)},
    }
    assert parent_cutoffs("fork_of_handoff", listed_ho, read, handoffs={"handoff"}) == {
        "handoff": 2, "root": 4,
    }
