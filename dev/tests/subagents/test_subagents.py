"""Subagent creation, visibility, completion and recovery."""

import json
import re
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from openai import APIConnectionError

import assembly
from core import attribution, entries, timeline
from helpers import attach_ask_when, entry_records
from settings import DEFAULTS
from core.asking import PARK
from dev.evalkit.scripted import ScriptedModel
from server.services import Refused
from server.main import build_runtime
from server.store import Store
from components.subagents.service import SubagentsService, last_end
from components.subagents import tool as subtools
from components.subagents.tool import PROMPTS, how_text, subagents
from helpers import bash
from test_loop import REQUEST
from test_park import FakeConsent, go, records
from test_runtime import run_until_idle, send
from components.usage.spend import Use
from sessions.entries import build_record, encode_record
from sessions.log import DamagedLog


def bind_commissioner(model, sid):
    for step in model.script:
        for name, args in step.get("tools", []):
            if name == "start_subagent":
                if args.get("context") == {"fork_from": "COMMISSIONER"}:
                    args["context"] = {"fork_from": sid}
                if args.get("contacts") == ["COMMISSIONER"]:
                    args["contacts"] = [sid]


def start(title="count", context="fresh", task="Count the files.", **extra):
    return {"tools": [("start_subagent", {
        "task": task, "context": context, "title": title, **extra,
    })]}


def answer(text):
    return {"content": text}


@pytest.fixture
def tree_runtime(paths, tmp_path):
    """tree_runtime(models, ask_when=fn, config={...},
    **limits) → a Runtime on the server's profile, each session's scripted
    model found by its title (a subagent's is the title it was started
    with); `runtime.settings_now`, the server's settings, which a test may
    change."""
    (tmp_path / "workspace").mkdir(exist_ok=True)
    # A window roomy enough that no task or report is cut for room: every
    # session in a tree is offered every means
    (paths.home / "models.toml").write_text("[ollama]\ncontext_window = 65536\n")

    def make(models, ask_when=None, consent=None, config=None,
             **limits):
        # The server's settings, read at each use: a dict a test may change
        settings_now = {**DEFAULTS, **(config or {})}

        def session(sid, info, log=None, ask=PARK):
            bind_commissioner(models[info["title"]], sid)
            built = assembly.server_session(
                paths, sid, info, log=log, ask=ask, client=models[info["title"]],
                instructions=None, workspace=tmp_path / "workspace",
                workspace_writes=True,
                limits={"model_retry_seconds": 0, **limits},
                config=lambda: settings_now,
            )
            return attach_ask_when(built, ask_when, confinement=info.get("confinement"))

        consent = consent or FakeConsent()
        runtime = build_runtime(paths, session, model="scripted",
                                make_consent=lambda model: consent,
                                config=lambda: settings_now)
        runtime.settings_now = settings_now
        return runtime

    return make


def children(runtime, sid):
    return [row["session"] for row in
            runtime.services["subagents"].store.children(sid)]


@pytest.mark.parametrize(("same_inbox", "lose_again"), [(False, False), (False, True), (True, True)])
def test_repaired_subagent_receipts_commit_the_parent_notice_before_wakeup(
    make_runtime, monkeypatch, same_inbox, lose_again,
):
    def offline_runtime(models):
        runtime = make_runtime(models)
        runtime.services["mcp_servers"].door = None
        return runtime

    def lose_log(runtime, child, answer):
        store = runtime.store
        row = store.next_queued(child)
        store.begin(row["arrival"], child)
        store.write(lambda db: store.save_turn_end(db, child, {
            "inbox": row["id"], "outcome": "answered", "answer": answer,
        }))
        runtime.log(child).path.write_bytes(b"")

    seed = offline_runtime({"Parent": ScriptedModel([{"content": "Ready."}])})
    try:
        parent = send(seed, "Parent", msg_id="opening")["session"]
        run_until_idle(seed)
        with monkeypatch.context() as paused:
            paused.setattr(seed, "wake", lambda *_: None)
            child, problem = seed.services["subagents"].start(
                parent, seed.live[parent], "Collect a result.", "fresh", "Child", 1,
            )
        assert problem is None
        lose_log(seed, child, "First result.")
    finally:
        seed.stop()
        seed.store.close()

    cut = offline_runtime({})
    try:
        publish = cut.publish

        def lose_wakeup(sid, event):
            if sid == child and entries.has(event["record"].entry, "turn_end"):
                raise OSError("Fixture cut after receipt commit.")
            return publish(sid, event)

        with monkeypatch.context() as paused:
            paused.setattr(cut, "publish", lose_wakeup)
            paused.setattr(cut, "dispatch", lambda *_: None)
            cut.start()
        first = cut.read_branch(child)[-1]
        first_notice = f"subagent:{child}:{first.entry.id}"
        assert cut.store.query("SELECT id FROM turn_receipts WHERE session = ?", child) == [{"id": first.entry.id}]
        assert cut.store.deliveries(parent, [first_notice]) == {first_notice: "queued"}
        assert cut.state(child).blocked
    finally:
        cut.stop()
        cut.store.close()

    def delivered(runtime):
        return [r.entry.get("inbox") for r in runtime.read_branch(parent)
                if attribution.is_turn_input(r.entry) and r.entry.get("source") == subtools.UP]

    first_parent = ScriptedModel([{"content": "I saw the first result."}])
    restored = offline_runtime({"Parent": first_parent})
    try:
        run_until_idle(restored)
        assert delivered(restored) == [first_notice] and len(first_parent.calls) == 1
    finally:
        restored.stop()
        restored.store.close()

    second_parent = ScriptedModel([{"content": "I saw the second result."}])
    next_boot = offline_runtime({"Parent": second_parent})
    try:
        if same_inbox:
            actor = {"kind": "caller", "id": "other", "label": "Other"}
            next_boot.store.admit(first.entry.get("inbox"), child, "user", "mcp",
                                  {"text": "Collect another result.", "actor": actor}, owner_key="caller:other")
        else:
            next_boot.store.admit("second-task", child, "user", "cli", {"text": "Collect another result."})
        lose_log(next_boot, child, "Second result.")
        run_until_idle(next_boot)
        second = next_boot.read_branch(child)[-1]
        assert first.seq == second.seq == 2 and first.entry.id != second.entry.id
        second_notice = f"subagent:{child}:{second.entry.id}"
        assert delivered(next_boot) == [first_notice, second_notice] and len(second_parent.calls) == 1
    finally:
        next_boot.stop()
        next_boot.store.close()

    if lose_again:
        next_boot.log(child).path.write_bytes(b"")
    final = offline_runtime({})
    try:
        run_until_idle(final)
        assert final.read_branch(child)[-1].entry.id == second.entry.id
        assert delivered(final) == [first_notice, second_notice]
        assert final.store.deliveries(parent, [first_notice, second_notice]) == {
            first_notice: "done", second_notice: "done",
        }
        assert {row["id"] for row in final.store.query("SELECT id FROM turn_receipts WHERE session = ?", child)} == {
            first.entry.id, second.entry.id,
        }
    finally:
        final.stop()
        final.store.close()


def notices(paths, sid, source):
    return [r.entry for r in records(paths, sid)
            if entries.has(r.entry, "notice") and r.entry.get("source") == source]


def tool_results(paths, sid):
    return [r.entry.get("result") for r in records(paths, sid)
            if entries.has(r.entry, "tool_result")]


def ends(paths, sid):
    return [r for r in records(paths, sid) if entries.has(r.entry, "turn_end")]


def report(text, to="PARENT"):
    """A message call to a session whose id `aim` fills in."""
    return {"tools": [("message", {"to": to, "message": text})]}


def aim(model, **ids):
    """Point a scripted session's messages at sessions known only once they
    exist: PARENT=..., OTHER=..."""
    for step in model.script:
        for name, args in step.get("tools", []):
            if name == "message" and args["to"] in ids:
                args["to"] = ids[args["to"]]


# ------------------------------------------------------------ starting one


def test_fresh_subagent_gets_the_goal_and_reports_in_one_reply(tree_runtime, paths):
    parent = ScriptedModel([start(), answer("Started it."), answer("It counted 3.")])
    child = ScriptedModel([answer("3 files.")])
    runtime = tree_runtime({"q": parent, "count": child})
    sid = send(runtime, "q")["session"]
    go(runtime)
    [kid] = children(runtime, sid)
    row = runtime.store.session(kid)
    assert (row["parent"], row["started_by"], row["title"]) == (sid, "zero", "count")
    assert tool_results(paths, sid)[0].startswith(f"Started subagent {kid} with a fresh context.")
    [task] = notices(paths, kid, "session")
    assert task.get("text") == f"[Agent: {sid}]\nCount the files."
    first, = child.calls
    assert [m["role"] for m in first] == ["system", "user"]
    assert first[1]["content"].startswith(f'<notice from="agent">\n[Agent: {sid}]\nCount the files.\n</notice>')
    assert not notices(paths, sid, "session")
    [receipt] = notices(paths, sid, "subagent")
    assert receipt.get("text").endswith("\n3 files.")
    assert [e.entry.get("answer") for e in ends(paths, sid)] == ["Started it.", "It counted 3."]
    assert not parent.script and not child.script


def test_in_process_child_reuses_the_parent_log_and_reads_the_current_row(
    tree_runtime, monkeypatch,
):
    runtime = tree_runtime({"q": ScriptedModel([])})
    sid = send(runtime, "q", msg_id="turn", mode="workspace", network="off")["session"]
    turn = runtime.store.next_queued(sid)
    runtime.store.begin(turn["arrival"], sid)
    session = runtime.harness(sid)
    session.open_turn("q", inbox="turn", source="cli")
    session.write("switch", to={"thinking_effort": "low"}, settings=session.settings)
    runtime.store.update_session(sid, title="renamed", model="fixture/current")
    updated = runtime.set_session(sid, mode="readOnly", network="on")
    assert updated["set"] == {"mode": "readOnly", "network": "on"}
    assert updated["next_turn"] is True
    assert updated["effective_pins"]["mode"] == "readOnly"
    assert updated["effective_pins"]["network"] == "on"
    seen = []
    original = timeline.read_record
    parents_read = []
    session_row = runtime.store.session

    def read(line, **options):
        seen.append(line)
        return original(line, **options)

    def look_up(session):
        if session == sid:
            parents_read.append(session)
        return session_row(session)

    monkeypatch.setattr(timeline, "read_record", read)
    monkeypatch.setattr(runtime.store, "session", look_up)
    service = runtime.services["subagents"]
    child, reason = service.start(sid, session, "Look", "fresh", "Child", 1)
    assert reason is None and seen == []
    assert parents_read == [sid]
    row = runtime.store.session(child)
    assert (row["model"], row["mode"], row["network"]) == ("fixture/current", "workspace", "off")
    assert json.loads(row["switch"]) == {"thinking_effort": "low"}
    [task] = runtime.store.rows(child)
    assert json.loads(task["payload"])["text"] == PROMPTS.text("task",
        parent=sid, task="Look",
    )

    outside = runtime.log(sid)
    outside.append("switch", to={"thinking_effort": "off"}, settings=session.settings)
    seen.clear()
    child = runtime.new_child(sid, "Outside caller", "cli")
    assert seen
    row = runtime.store.session(child)
    assert (row["mode"], row["network"]) == ("workspace", "off")
    assert json.loads(row["switch"]) == {"thinking_effort": "off"}


def test_a_fork_subagent_starts_from_the_parents_finished_turns(tree_runtime,
                                                                paths):
    parent = ScriptedModel([
        answer("One."),
        start(title="look", context={"fork_from": "COMMISSIONER"}, task="Look again."),
        answer("Started."),
    ])
    child = ScriptedModel([answer("Looked.")])
    runtime = tree_runtime({"first": parent, "look": child})
    sid = send(runtime, "first")["session"]
    go(runtime)
    send(runtime, "second", session=sid)
    go(runtime)
    [kid] = children(runtime, sid)
    head = records(paths, kid)[0]
    assert head.entry.get("forked_from")["session"] == sid
    assert head.entry.get("forked_from")["started_by"] == "zero"
    # Its copy ends at the parent's last finished turn: this one's not in it
    assert [r.entry.get("text") for r in records(paths, kid)
            if attribution.is_turn_input(r.entry)][:1] == ["first"]
    assert "second" not in [r.entry.get("text") for r in records(paths, kid)]
    call = child.calls[0]
    # The system message byte for byte, then the finished turn: cached
    assert call[:3] == parent.calls[1][:3]
    texts = [m["content"] for m in call[3:]]
    assert any(t.startswith('<notice from="fork">\nYou are in a subagent fork of '
                            f'session {sid} ("first")') for t in texts)
    note = next(t for t in texts if t.startswith('<notice from="environment">'))
    assert f"- agent_id: {kid}" in note and f"- commissioned by: agent:{sid}" in note
    assert "- mode: workspace — permission requests for tool calls are refused" in note
    assert any("Look again." in t for t in texts)


def test_a_subagent_from_a_first_turn_starts_from_the_system_message_alone(
    tree_runtime, paths
):
    parent = ScriptedModel([start(context={"fork_from": "COMMISSIONER"}), answer("Started.")])
    child = ScriptedModel([answer("3.")])
    runtime = tree_runtime({"q": parent, "count": child})
    sid = send(runtime, "q")["session"]
    go(runtime)
    [kid] = children(runtime, sid)
    call = child.calls[0]
    assert call[0] == parent.calls[0][0]
    assert not any(m.get("content") == "q" for m in call)


def test_bad_arguments_start_nothing(tree_runtime, paths):
    parent = ScriptedModel([
        start(context="clone"), start(minutes=0), start(title=" "),
        answer("ok"),
    ])
    runtime = tree_runtime({"q": parent})
    sid = send(runtime, "q")["session"]
    go(runtime)
    first, second, third = tool_results(paths, sid)
    assert "bad call to start_subagent" in first and "context" in first
    assert "unknown arguments ['minutes']" in second
    assert third == "Error: title is empty."
    assert children(runtime, sid) == []


def test_without_a_server_there_are_no_subagents(scripted):
    session, _ = scripted([])
    names = [s["function"]["name"] for s in session.tool_schemas()]
    assert not {"start_subagent", "message", "subagents"} & set(names)
    assert "usage" in names


# ------------------------------------------------------------ depth


def two_levels(tree_runtime, *, config=None):
    """A tree two levels deep, at rest: (runtime, top, level 1, level 2)."""
    top = ScriptedModel([start(title="one"), answer("Started."),
                         answer("Heard.")])
    one = ScriptedModel([start(title="two"), answer("Started two.")])
    two = ScriptedModel([answer("Done.")])
    runtime = tree_runtime({"q": top, "one": one, "two": two}, config=config)
    sid = send(runtime, "q")["session"]
    go(runtime)
    [first] = children(runtime, sid)
    [second] = children(runtime, first)
    return runtime, sid, first, second


def offered(runtime, session_id):
    """Whether the session's next model call offers start_subagent."""
    return "start_subagent" in [
        s["function"]["name"] for s in runtime.harness(session_id).tool_schemas()]


def test_at_the_last_level_start_subagent_is_offered_and_a_call_refused(
    tree_runtime
):
    # Offered at every level, so a fork's tools stay its parent's (and its
    # cache whole); the last level's call says why it didn't start
    runtime, sid, first, second = two_levels(
        tree_runtime, config={"max_subagent_depth": 2},
    )
    assert [offered(runtime, s) for s in (sid, first, second)] == [True] * 3
    schema = next(s for s in runtime.harness(sid).tool_schemas()
                  if s["function"]["name"] == "start_subagent")
    assert schema["function"]["description"].endswith(
        "The subagent depth limit is 2 levels below the starter.")
    service = runtime.services["subagents"]
    assert [service.depth(s) for s in (sid, first, second)] == [0, 1, 2]
    found = runtime.harness(second).tool_context["session_subagents"]
    assert found.start("More.", "fresh", "three") == (
        None, "Not started: this session is at level 2, and subagents go 2 "
              "levels below a session the user started.")
    assert children(runtime, second) == []


def test_depth_is_the_servers_setting_and_0_is_off_for_every_session(
    tree_runtime, paths
):
    top = ScriptedModel([start(title="one"), answer("Started."),
                         answer("Heard.")])
    one = ScriptedModel([answer("Done.")])
    runtime = tree_runtime({"q": top, "one": one},
                           config={"max_subagent_depth": 1})
    sid = send(runtime, "q")["session"]
    go(runtime)
    [first] = children(runtime, sid)
    found = runtime.harness(first).tool_context["session_subagents"]
    assert found.start("More.", "fresh", "two")[1] == (
        "Not started: this session is at level 1, and subagents go 1 level "
        "below a session the user started.")
    assert offered(runtime, sid) and offered(runtime, first)
    # 0 in the server's settings means unlimited depth while subagents is enabled
    runtime.settings_now["max_subagent_depth"] = 0
    assert offered(runtime, sid) and offered(runtime, first)
    schema = next(s for s in runtime.harness(sid).tool_schemas()
                  if s["function"]["name"] == "start_subagent")
    assert schema["function"]["description"].endswith(
        "Subagents can start further subagents at any depth within their own permissions.")
    # subagents = False turns subagents off at the next model call and refuses stray calls
    runtime.settings_now["subagents"] = False
    assert not offered(runtime, sid) and not offered(runtime, first)
    mine = runtime.harness(sid).tool_context["session_subagents"]
    assert mine.start("More.", "fresh", "two") == (
        None, "Not started: subagents are disabled (subagents is false).")
    # And on again with an explicit depth cap
    runtime.settings_now["subagents"] = True
    runtime.settings_now["max_subagent_depth"] = 3
    assert offered(runtime, sid)
    schema = next(s for s in runtime.harness(sid).tool_schemas()
                  if s["function"]["name"] == "start_subagent")
    assert schema["function"]["description"].endswith(
        "The subagent depth limit is 3 levels below the starter.")


def test_a_question_waiting_on_the_user_goes_to_the_top_session(
    tree_runtime, paths, monkeypatch
):
    # A subagent's question goes to the top of the session tree.
    runtime, sid, first, second = two_levels(tree_runtime)
    [ask] = entry_records([{"type": "ask", "ask": "a1", "why": "rule: touch"}])
    monkeypatch.setattr(timeline, "parked_ask", lambda records, **options: ask)
    service = runtime.services["subagents"]
    service.turn_ended(second, "waiting")
    # The notice wakes the root. Drain it before its temporary home disappears.
    go(runtime)
    [waiting] = service.runtime.store.query(
        "SELECT * FROM inbox WHERE id = ?", f"subagent:{second}:a1")
    assert waiting["session"] == sid and waiting["source"] == "subagent"
    assert json.loads(waiting["payload"])["text"] == (
        f'Subagent {second} ("two") of agent {first} is waiting for the '
        "user's answer to a question (rule: touch).")


def test_an_unattended_subagent_refuses_a_crossing(tree_runtime, paths, tmp_path):
    parent = ScriptedModel([start(title="child"), answer("Started.")])
    target = tmp_path / "outside"
    child = ScriptedModel([
        {"tools": [("run_command", {"command": f"touch {target}",
                            "outside_sandbox": True})]},
        answer("Done."),
    ])
    runtime = tree_runtime({"q": parent, "child": child})
    sid = send(runtime, "q", network="on")["session"]
    go(runtime)
    [kid] = children(runtime, sid)
    row = runtime.store.session(kid)
    assert (row["mode"], row["network"]) == ("workspace", "on")
    assert not any(entries.has(r.entry, "ask") for r in records(paths, kid))
    assert any("workspace session has no approver" in text for text in tool_results(paths, kid))
    assert not target.exists()


# ------------------------------------------------------------ messages


def test_only_explicit_contacts_can_receive_a_message(tree_runtime, paths):
    other = ScriptedModel([answer("Here.")])
    parent = ScriptedModel([
        start(title="talker", contacts=["COMMISSIONER"]), answer("Started."),
        answer("Got it."), answer("Complete."),
    ])
    child = ScriptedModel([
        report("hello"), report("hi there", to="OTHER"), report("x", to="nowhere"), answer("Sent."),
    ])
    runtime = tree_runtime({"elsewhere": other, "q": parent, "talker": child})
    elsewhere = send(runtime, "elsewhere")["session"]
    go(runtime)
    sid = send(runtime, "q")["session"]
    aim(child, PARENT=sid, OTHER=elsewhere)
    go(runtime)
    [kid] = children(runtime, sid)
    assert tool_results(paths, kid) == [
        f"Sent to agent {sid}.",
        f"Not sent: Agent {elsewhere!r} is outside the available contacts.",
        "Not sent: Agent 'nowhere' is outside the available contacts.",
    ]
    assert [r.get("text") for r in notices(paths, sid, "session")] == [f"[Agent: {kid}]\nhello"]
    assert not notices(paths, elsewhere, "session")
    assert len(other.calls) == 1
    assert unsent(paths, sid)[-1].endswith("Sent.")


# ------------------------------------------------------------ the harness's word


def test_a_turn_a_subagent_couldnt_finish_is_told_to_its_parent(tree_runtime,
                                                                 paths):
    down = APIConnectionError(request=REQUEST)
    parent = ScriptedModel([start(title="count"), answer("Started."),
                            answer("It failed; noted.")])
    child = ScriptedModel([{"raise": down}])
    runtime = tree_runtime({"q": parent, "count": child}, model_retries=0)
    sid = send(runtime, "q")["session"]
    go(runtime)
    [kid] = children(runtime, sid)
    assert ends(paths, kid)[-1].entry.get("outcome") == "model_error"
    [told] = notices(paths, sid, "subagent")
    assert told.get("text").startswith(
        f'Subagent {kid} ("count") ended a turn without finishing it '
        "(model_error")
    assert "weighted tokens" in told.get("text") and "estimate" not in told.get("text")
    assert ends(paths, sid)[-1].entry.get("answer") == "It failed; noted."


def test_a_stop_ends_one_turn_of_a_subagent_below_and_its_parent_is_told(
    tree_runtime, paths
):
    parent = ScriptedModel([start(title="slow"), answer("Started."),
                            answer("It stopped.")])
    child = ScriptedModel([bash("sleep 5"), answer("never")])
    runtime = tree_runtime({"q": parent, "slow": child})
    sid = send(runtime, "q")["session"]
    runtime.start()
    service = runtime.services["subagents"]
    deadline = time.monotonic() + 10
    kid = None
    while time.monotonic() < deadline:
        found = children(runtime, sid)
        if found and found[0] in runtime.running:
            kid = found[0]
            break
        time.sleep(0.05)
    assert kid is not None
    assert service.stop(kid, sid) == (
        f"Not stopped: {sid} isn't a subagent below this session.")
    # Under load its row says running a moment before its turn can be
    # stopped ("had no turn running"): try until it can
    said = ""
    while time.monotonic() < deadline:
        said = service.stop(sid, kid)
        if said.startswith(f"Stopped {kid}'s turn"):
            break
        time.sleep(0.05)
    assert said.startswith(f"Stopped {kid}'s turn")
    go(runtime)
    assert ends(paths, kid)[-1].entry.get("outcome") == "interrupted"
    [told] = notices(paths, sid, "subagent")
    assert f'Subagent {kid} ("slow") was stopped (stop from session {sid})' in (
        told.get("text"))
    # At rest now: a stop finds no turn
    assert service.stop(sid, kid) == f"{kid} had no turn running."


def test_how_a_turn_it_couldnt_finish_reads():
    assert how_text("interrupted", "stop from session s1") == (
        "was stopped (stop from session s1)")
    assert how_text("model_error", "the server is down") == (
        "ended a turn without finishing it (model_error: the server is down)")


def test_a_forks_last_turn_is_its_own_and_none_reads_as_none_yet():
    # A fork's copied turns are its parent's: before its own first turn
    # ends, `subagents` showed the parent's answer as the subagent's
    head, copied, own = entry_records([
        {"type": "session", "seq": 1, "forked_from": {"session": "p", "seq": 3}},
        {"type": "turn_end", "seq": 3, "answer": "The parent's."},
        {"type": "turn_end", "seq": 6, "answer": "Mine."},
    ])
    assert last_end([head, copied]) is None
    assert last_end([head, copied, own]) is own

    class Running:
        def look(self, id):
            return {"id": id, "this": False, "title": "count", "depth": 1,
                    "started_by": "zero", "state": "running", "outcome": None,
                    "use": Use(seconds=2),
                    "ended": False, "answer": None}

    text = subagents("read", id="s2", session_subagents=Running())
    assert text.endswith("No turn of its own has ended yet.")


def unsent(paths, sid):
    return [n.get("text") for n in notices(paths, sid, "subagent")]


def test_an_answer_it_didnt_send_reaches_its_parent_whoever_started_it(
    tree_runtime, paths
):
    # A parent's task once told its subagents "Prefer: your final turn ends
    # with the full report text": five of seven ended so, and their reports
    # reached the parent only because it polled. The harness passes such an
    # answer up (DSH's settlement notice)
    parent = ScriptedModel([start(title="count"), answer("Started."),
                            answer("3, noted."), answer("Still 3, noted.")])
    child = ScriptedModel([answer("3 files."), answer("Still 3.")])
    runtime = tree_runtime({"q": parent, "count": child})
    sid = send(runtime, "q")["session"]
    go(runtime)
    [kid] = children(runtime, sid)
    [first] = unsent(paths, sid)
    assert first.startswith(f'Subagent {kid} ("count") finished. Total usage is ')
    assert "weighted tokens.\n3 files." in first
    assert "estimate" not in first
    # The user's own turn there: its answer goes up too
    send(runtime, "how many now?", session=kid)
    go(runtime)
    assert unsent(paths, sid)[-1].endswith("\nStill 3.")
    assert [e.entry.get("answer") for e in ends(paths, sid)][-2:] == [
        "3, noted.", "Still 3, noted."]
    assert not parent.script


def test_an_update_then_more_work_then_an_answer_both_reach_the_parent(
    tree_runtime, paths
):
    # A call after the message voids it (DSH): the answer may hold more
    parent = ScriptedModel([start(title="count", contacts=["COMMISSIONER"]), answer("Started."),
                            answer("Noted."), answer("Noted.")])
    child = ScriptedModel([report("Halfway: 2 so far."),
                           {"tools": [("subagents", {"action": "list"})]},
                           answer("Done: 3 files.")])
    runtime = tree_runtime({"q": parent, "count": child})
    sid = send(runtime, "q")["session"]
    aim(child, PARENT=sid)
    go(runtime)
    [kid] = children(runtime, sid)
    [message] = notices(paths, sid, "session")
    assert message.get("text").endswith("\nHalfway: 2 so far.")
    [passed] = unsent(paths, sid)
    assert passed.endswith("\nDone: 3 files.")


def test_a_progress_message_never_suppresses_a_final_receipt(
    tree_runtime, paths
):
    # Seen once: the report sent, one more command, then the turn ended
    # with the same report, its marks changed and a label dropped; the
    # parent read it twice
    sent = "Done: 3 files.\nCited lines: `a.py:1`, `b.py:2`."
    parent = ScriptedModel([start(title="count", contacts=["COMMISSIONER"]), answer("Started."),
                            answer("Noted."), answer("Complete.")])
    child = ScriptedModel([report(sent), {"tools": [("subagents", {"action": "list"})]},
                           answer("**Done:** 3 files.\n\n`a.py:1`, `b.py:2`.")])
    runtime = tree_runtime({"q": parent, "count": child})
    sid = send(runtime, "q")["session"]
    aim(child, PARENT=sid)
    go(runtime)
    [message] = notices(paths, sid, "session")
    assert message.get("text").endswith("\n" + sent)
    assert unsent(paths, sid)[-1].endswith("**Done:** 3 files.\n\n`a.py:1`, `b.py:2`.")
    assert not child.script and not parent.script


def test_an_answer_line_the_message_lacked_passes_the_answer_up(
    tree_runtime, paths
):
    parent = ScriptedModel([start(title="count", contacts=["COMMISSIONER"]), answer("Started."),
                            answer("Noted."), answer("Noted.")])
    child = ScriptedModel([report("Done: 3 files."),
                           {"tools": [("subagents", {"action": "list"})]},
                           answer("Done: 3 files.\nOne is empty.")])
    runtime = tree_runtime({"q": parent, "count": child})
    sid = send(runtime, "q")["session"]
    aim(child, PARENT=sid)
    go(runtime)
    [passed] = unsent(paths, sid)
    assert passed.endswith("\nDone: 3 files.\nOne is empty.")


def test_a_message_that_didnt_go_through_leaves_the_answer_to_pass_up(
    tree_runtime, paths
):
    # A typo'd id, as seen twice: "Not sent", and the answer goes up
    parent = ScriptedModel([start(title="count"), answer("Started."),
                            answer("Noted.")])
    child = ScriptedModel([report("3 files.", to="20260909-000000-0000"),
                           answer("Sent: 3 files.")])
    runtime = tree_runtime({"q": parent, "count": child})
    sid = send(runtime, "q")["session"]
    go(runtime)
    [kid] = children(runtime, sid)
    assert tool_results(paths, kid)[0].startswith("Not sent: Agent ")
    assert notices(paths, sid, "session") == []
    [passed] = unsent(paths, sid)
    assert passed.endswith("\nSent: 3 files.")


# ------------------------------------------------------------ the user's


def test_a_users_fork_of_a_subagent_is_the_users(tree_runtime, paths):
    parent = ScriptedModel([start(title="count"), answer("Started.")])
    child = ScriptedModel([answer("3 files."), answer("Again: 3.")])
    runtime = tree_runtime({"q": parent, "count": child})
    sid = send(runtime, "q")["session"]
    go(runtime)
    [kid] = children(runtime, sid)
    made = runtime.fork(kid)["session"]
    assert (made["parent"], made["started_by"]) == (kid, "user")
    service = runtime.services["subagents"]
    assert service.depth(made["id"]) == 0
    assert made["id"] not in service.members(sid)
    send(runtime, "count again", session=made["id"])
    go(runtime)
    # It runs in its own mode, its own session at the top of its tree
    assert "runs_as" not in runtime.harness(made["id"]).settings
    assert service.root(made["id"]) == made["id"]


def test_a_fork_subagents_rewind_points_start_after_its_task(tree_runtime,
                                                             paths):
    parent = ScriptedModel([answer("One."), start(context={"fork_from": "COMMISSIONER"}),
                            answer("Started.")])
    child = ScriptedModel([answer("3."), answer("3 again.")])
    runtime = tree_runtime({"first": parent, "count": child})
    sid = send(runtime, "first")["session"]
    go(runtime)
    send(runtime, "second", session=sid)
    go(runtime)
    [kid] = children(runtime, sid)
    # Its task is ZERO's, so no point is before the user speaks there
    assert runtime.rewind_points(kid) == []
    send(runtime, "and again", session=kid)
    go(runtime)
    copied_to = records(paths, kid)[0].entry.get("forked_from")["seq"]
    points = runtime.rewind_points(kid)
    assert len(points) == 1 and points[0]["seq"] > copied_to
    copied_user = next(r.seq for r in records(paths, kid)
                       if attribution.is_turn_input(r.entry))
    with pytest.raises(Refused):
        runtime.rewind(kid, copied_user)


# ------------------------------------------------------------ its use


def test_usage_lists_actual_subagent_use(tree_runtime, paths):
    parent = ScriptedModel([
        start(title="count"), answer("Started."),
        {"tools": [("usage", {})]}, answer("That much."),
    ])
    child = ScriptedModel([answer("3.")])
    runtime = tree_runtime({"q": parent, "count": child})
    sid = send(runtime, "q")["session"]
    go(runtime)
    [kid] = children(runtime, sid)
    send(runtime, "how much so far?", session=sid)
    go(runtime)
    result = tool_results(paths, sid)[-1]
    lines = result.split("\n")
    assert lines[1].startswith("This session in all, its subagents' included: ")
    # The context's size stands with the session's own lines, the list last
    assert lines[2].startswith("The context now: ")
    assert lines[3].startswith("Auto-compaction line: ")
    assert lines[4] == "Its subagents:"
    assert re.match(rf'- {kid} "count" \(idle\): \d+ s, ', lines[5])
    assert lines[5].endswith("weighted tokens")
    assert "estimate" not in lines[5]
    assert "$" not in result


def test_the_parent_gets_one_terminal_notice_without_estimates(
    tree_runtime, paths
):
    parent = ScriptedModel([start(title="count"),
                            answer("Started."), answer("Heard."),
                            answer("Noted.")])
    child = ScriptedModel([bash("sleep 0.1"), answer("3.")])
    runtime = tree_runtime({"q": parent, "count": child})
    sid = send(runtime, "q")["session"]
    go(runtime)
    [kid] = children(runtime, sid)
    [passed] = [r.get("text") for r in notices(paths, sid, "subagent")]
    assert passed.startswith(f'Subagent {kid} ("count")')
    assert "weighted tokens" in passed and "estimate" not in passed
    assert passed.endswith("\n3.")
    assert ends(paths, kid)[-1].entry.get("answer") == "3."
    row = runtime.services["subagents"].store.subagent(kid)
    assert not any("estimate" in name for name in row)


def test_settled_names_the_subagents_at_work_and_delete_waits_for_them(
    tree_runtime, paths
):
    parent = ScriptedModel([start(title="count"), answer("Started."),
                            answer("Heard.")])
    child = ScriptedModel([answer("3.")])
    runtime = tree_runtime({"q": parent, "count": child})
    sid = send(runtime, "q")["session"]
    go(runtime)
    service = runtime.services["subagents"]
    assert service.settled(sid) == {"subagents": []}
    assert service.refuse_delete(sid) is None


# ------------------------------------------------------------ old homes


BEFORE_0_6_7 = """
CREATE TABLE sessions (
    id TEXT PRIMARY KEY, title TEXT NOT NULL, source TEXT NOT NULL,
    model TEXT NOT NULL, mode TEXT NOT NULL,
    network TEXT NOT NULL DEFAULT 'on', workspace TEXT NOT NULL,
    state TEXT NOT NULL, created_at REAL NOT NULL, updated_at REAL NOT NULL,
    seen_seq INTEGER NOT NULL DEFAULT 0, seen_at REAL,
    end_seq INTEGER NOT NULL DEFAULT 0, archived INTEGER NOT NULL DEFAULT 0,
    switch TEXT, parent TEXT
);
CREATE TABLE rounds (
    id TEXT PRIMARY KEY, session TEXT NOT NULL REFERENCES sessions(id),
    objective TEXT NOT NULL, done_check TEXT, state TEXT NOT NULL,
    round_count INTEGER NOT NULL DEFAULT 1,
    budget_rounds INTEGER NOT NULL, budget_minutes REAL NOT NULL,
    budget_dollars REAL NOT NULL,
    spent_minutes REAL NOT NULL DEFAULT 0, spent_dollars REAL NOT NULL DEFAULT 0,
    failed_count INTEGER NOT NULL DEFAULT 0, round_inbox TEXT, last_status TEXT,
    check_exit_code INTEGER, check_output_path TEXT,
    started_at REAL NOT NULL, ended_at REAL
);
INSERT INTO sessions (id, title, source, model, mode, workspace, state,
    created_at, updated_at, parent) VALUES ('s1', 'A', 'cli', 'm', 'default',
    '/w', 'idle', 100.0, 200.0, NULL);
INSERT INTO rounds (id, session, objective, state, budget_rounds,
    budget_minutes, budget_dollars, started_at) VALUES ('rounds-1', 's1',
    'build it', 'waiting', 3, 30.0, 0.5, 150.0);
"""


def test_a_database_from_0_6_6_is_refused_unchanged(tmp_path):
    path = tmp_path / "state.sqlite"
    db = sqlite3.connect(path)
    db.executescript(BEFORE_0_6_7)
    db.commit()
    db.close()
    services = [SubagentsService()]
    before = path.read_bytes()
    with pytest.raises(ValueError, match="zero update --home"):
        Store(path, [s.schema for s in services])
    assert path.read_bytes() == before
    assert list(tmp_path.iterdir()) == [path]


# A database as 0.6.7 left it: estimates in dollars, none in weighted tokens
BEFORE_0_6_8 = """
CREATE TABLE sessions (
    id TEXT PRIMARY KEY, title TEXT NOT NULL, source TEXT NOT NULL,
    model TEXT NOT NULL, mode TEXT NOT NULL,
    network TEXT NOT NULL DEFAULT 'on', workspace TEXT NOT NULL,
    state TEXT NOT NULL, created_at REAL NOT NULL, updated_at REAL NOT NULL,
    seen_seq INTEGER NOT NULL DEFAULT 0, seen_at REAL,
    end_seq INTEGER NOT NULL DEFAULT 0, archived INTEGER NOT NULL DEFAULT 0,
    switch TEXT, parent TEXT, started_by TEXT
);
CREATE TABLE rounds (
    id TEXT PRIMARY KEY, session TEXT NOT NULL REFERENCES sessions(id),
    objective TEXT NOT NULL, done_check TEXT, state TEXT NOT NULL,
    round_count INTEGER NOT NULL DEFAULT 1,
    estimate_rounds INTEGER NOT NULL, estimate_minutes REAL NOT NULL,
    estimate_dollars REAL NOT NULL,
    spent_minutes REAL NOT NULL DEFAULT 0, spent_dollars REAL NOT NULL DEFAULT 0,
    failed_count INTEGER NOT NULL DEFAULT 0, round_inbox TEXT, last_status TEXT,
    check_exit_code INTEGER, check_output_path TEXT,
    started_at REAL NOT NULL, ended_at REAL, past_estimate_at REAL
);
CREATE TABLE subagents (
    session TEXT PRIMARY KEY REFERENCES sessions(id), parent TEXT NOT NULL,
    start_from TEXT NOT NULL, depth INTEGER NOT NULL,
    started_from_seq INTEGER, estimate_minutes REAL NOT NULL,
    estimate_dollars REAL NOT NULL, past_estimate_at REAL,
    started_at REAL NOT NULL
);
INSERT INTO sessions (id, title, source, model, mode, workspace, state,
    created_at, updated_at, parent, started_by) VALUES
    ('s1', 'A', 'cli', 'm', 'ask', '/w', 'idle', 100.0, 200.0, NULL, NULL),
    ('s2', 'B', 'zero', 'm', 'ask', '/w', 'idle', 110.0, 200.0, 's1', 'zero');
INSERT INTO rounds (id, session, objective, state, round_count, estimate_rounds,
    estimate_minutes, estimate_dollars, spent_minutes, spent_dollars,
    started_at) VALUES ('rounds-1', 's1', 'build it', 'running', 2, 3, 30.0,
    0.5, 12.0, 0.12, 150.0);
INSERT INTO subagents (session, parent, start_from, depth, started_from_seq,
    estimate_minutes, estimate_dollars, started_at) VALUES ('s2', 's1',
    'handoff', 1, 4, 5.0, 0.1, 160.0);
"""


def test_a_database_from_0_6_7_is_refused_unchanged(
    tmp_path
):
    # 0.6.8 counts in weighted tokens: the columns are added beside the
    # dollars, which nothing converts (an old row stays as it was written)
    path = tmp_path / "state.sqlite"
    db = sqlite3.connect(path)
    db.executescript(BEFORE_0_6_8)
    db.commit()
    db.close()
    services = [SubagentsService()]
    before = path.read_bytes()
    with pytest.raises(ValueError, match="zero update --home"):
        Store(path, [s.schema for s in services])
    assert path.read_bytes() == before
    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize("update_before_boot", [False, True])
def test_pre_delivery_sqlite_snapshot_projects_child_answered_terminal_once(
    make_runtime, paths, tmp_path, monkeypatch, update_before_boot, update_interrupted_home,
):
    def offline_runtime(models):
        runtime = make_runtime(models)
        runtime.services["mcp_servers"].door = None
        return runtime

    snapshot = tmp_path / "pre-delivery.sqlite"
    seed = offline_runtime({
        "Parent": ScriptedModel([{"content": "Parent ready."}]),
        "Child": ScriptedModel([{"content": "Saved child answer."}]),
    })
    try:
        parent = send(seed, "Parent", msg_id="opening")["session"]
        run_until_idle(seed)
        with monkeypatch.context() as paused:
            paused.setattr(seed, "wake", lambda *_: None)
            child, problem = seed.services["subagents"].start(
                parent, seed.live[parent], "Collect data.", "fresh", "Child", 1,
            )
        assert problem is None
        task = seed.store.next_queued(child)
        assert task["status"] == "queued" and seed.store.session(child)["log_seq"] == 0

        # Take a clean pre-delivery SQLite snapshot while child's inbox is still queued.
        src = sqlite3.connect(paths.db)
        dst = sqlite3.connect(snapshot)
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()

        # Now let the child complete its turn and persist turn_end to its log without waking parent.
        with monkeypatch.context() as paused:
            paused.setattr(seed, "wake", lambda *_: None)
            seed.run_turn(child, task)
        end = seed.read_branch(child)[-1]
        assert end.entry.get("outcome") == "answered"
        assert end.entry.get("answer") == "Saved child answer."
    finally:
        seed.stop()
        seed.store.close()

    # Restore the pre-delivery SQLite snapshot beside the child's answered log.
    for suffix in ("", "-wal", "-shm"):
        candidate = paths.db.with_name(paths.db.name + suffix)
        candidate.unlink(missing_ok=True)
    paths.db.write_bytes(snapshot.read_bytes())
    if update_before_boot:
        update_interrupted_home()

    notice_id = f"subagent:{child}:{end.entry.id}"
    parent_model = ScriptedModel([{"content": "Received child answer."}])
    for _ in range(2):
        child_model = ScriptedModel([{"content": "Child must not rerun."}])
        boot = offline_runtime({"Parent": parent_model, "Child": child_model})
        try:
            run_until_idle(boot)
            assert boot.store.deliveries(child, [task["id"]]) == {task["id"]: "done"}
            assert boot.store.session(child)["state"] == "idle"
            assert boot.store.session(child)["log_seq"] == end.seq
            assert boot.store.query("SELECT id FROM turn_receipts WHERE session = ?", child) == [
                {"id": end.entry.id},
            ]
            assert boot.store.deliveries(parent, [notice_id]) == {notice_id: "done"}
            parent_notices = notices(paths, parent, subtools.UP)
            assert [n.get("inbox") for n in parent_notices] == [notice_id]
            assert "Saved child answer." in parent_notices[0].get("text")
            assert len(parent_model.calls) == 1
            assert child_model.calls == []
        finally:
            boot.stop()
            boot.store.close()


def test_unreadable_grandchild_does_not_block_healthy_child_completion(
    make_runtime, paths, monkeypatch,
):
    def offline_runtime(models):
        runtime = make_runtime(models)
        runtime.services["mcp_servers"].door = None
        return runtime

    seed = offline_runtime({
        "Parent": ScriptedModel([
            {"content": "Parent ready."},
            {"content": "Parent got answer."},
            {"content": "Parent got child follow-up."},
        ]),
        "Child": ScriptedModel([
            {"content": "Child initial."},
            {"content": "Child noted grandchild."},
        ]),
        "Grandchild": ScriptedModel([{"content": "Grandchild initial."}]),
    })
    grandchild_path = None
    try:
        parent = send(seed, "Parent", msg_id="p1")["session"]
        run_until_idle(seed)
        with monkeypatch.context() as paused:
            paused.setattr(seed, "wake", lambda *_: None)
            child, problem = seed.services["subagents"].start(
                parent, seed.live[parent], "Run child.", "fresh", "Child", 1,
            )
        assert problem is None
        seed.run_turn(child, seed.store.next_queued(child))
        with monkeypatch.context() as paused:
            paused.setattr(seed, "wake", lambda *_: None)
            grandchild, problem = seed.services["subagents"].start(
                child, seed.live[child], "Run grandchild.", "fresh", "Grandchild", 2,
            )
        assert problem is None
        seed.run_turn(grandchild, seed.store.next_queued(grandchild))
        grandchild_path = paths.sessions / f"{grandchild}.jsonl"
        assert grandchild_path.is_file()
        # Drain the initial notices before testing live child completion with unreadable grandchild.
        assert seed.wait(timeout=5)
        assert seed.store.unfinished_rows() == []
    finally:
        seed.stop()
        seed.states.clear()
        seed.store.close()

    try:
        grandchild_path.chmod(0o000)
        with pytest.raises(PermissionError):
            grandchild_path.read_bytes()

        parent_model = ScriptedModel([{"content": "Parent received saved answer."}])
        child_model = ScriptedModel([{"content": "Healthy child saved answer."}])
        live = offline_runtime({"Parent": parent_model, "Child": child_model})
        try:
            live.store.admit("child-turn-2", child, "user", "cli", {"text": "Finish and report."})
            run_until_idle(live)
            end = live.read_branch(child)[-1]
            assert end.entry.get("inbox") == "child-turn-2"
            assert end.entry.get("outcome") == "answered"
            assert end.entry.get("answer") == "Healthy child saved answer."
            assert live.store.deliveries(child, ["child-turn-2"]) == {"child-turn-2": "done"}
            assert live.store.session(child)["state"] == "idle"
            notice_id = f"subagent:{child}:{end.entry.id}"
            assert live.store.deliveries(parent, [notice_id]) == {notice_id: "done"}
            delivered = [n for n in notices(paths, parent, subtools.UP) if n.get("inbox") == notice_id]
            assert len(delivered) == 1
            assert "Healthy child saved answer." in delivered[0].get("text")
            assert "incomplete" in delivered[0].get("text")
            assert len(child_model.calls) == 1 and len(parent_model.calls) == 1
        finally:
            live.stop()
            live.store.close()

        for _ in range(2):
            boot = offline_runtime({
                "Parent": ScriptedModel([{"content": "Must not rerun parent."}]),
                "Child": ScriptedModel([{"content": "Must not rerun child."}]),
            })
            try:
                run_until_idle(boot)
                assert boot.store.deliveries(child, ["child-turn-2"]) == {"child-turn-2": "done"}
                assert boot.store.session(child)["state"] == "idle"
                delivered = [n for n in notices(paths, parent, subtools.UP) if n.get("inbox") == notice_id]
                assert len(delivered) == 1
            finally:
                boot.stop()
                boot.store.close()
    finally:
        if grandchild_path is not None and grandchild_path.exists():
            grandchild_path.chmod(0o600)


@pytest.mark.parametrize("mode", ["missing_established", "damaged_suffix", "unstarted_control"])
def test_missing_or_damaged_established_grandchild_marks_usage_incomplete_while_unstarted_does_not(
    make_runtime, paths, monkeypatch, mode,
):
    def offline_runtime(models):
        runtime = make_runtime(models)
        runtime.services["mcp_servers"].door = None
        return runtime

    seed = offline_runtime({
        "Parent": ScriptedModel([
            {"content": "Parent ready."},
            {"content": "Parent got initial."},
            {"content": "Parent got follow-up."},
        ]),
        "Child": ScriptedModel([
            {"content": "Child initial.", "prompt_tokens": 50, "completion_tokens": 10},
            {"content": "Child noted grandchild.", "prompt_tokens": 50, "completion_tokens": 10},
        ]),
        "Grandchild": ScriptedModel([
            {"content": "Grandchild initial.", "prompt_tokens": 550, "completion_tokens": 50},
        ]),
    })
    try:
        parent = send(seed, "Parent", msg_id="p1")["session"]
        run_until_idle(seed)
        with monkeypatch.context() as paused:
            paused.setattr(seed, "wake", lambda *_: None)
            child, problem = seed.services["subagents"].start(
                parent, seed.live[parent], "Run child.", "fresh", "Child", 1,
            )
            assert problem is None
            seed.run_turn(child, seed.store.next_queued(child))
            grandchild, problem = seed.services["subagents"].start(
                child, seed.live[child], "Run grandchild.", "fresh", "Grandchild", 2,
            )
        assert problem is None
        grandchild_path = paths.sessions / f"{grandchild}.jsonl"
        if mode != "unstarted_control":
            with monkeypatch.context() as paused:
                paused.setattr(seed, "wake", lambda *_: None)
                seed.run_turn(grandchild, seed.store.next_queued(grandchild))
            assert grandchild_path.is_file()
            seed.dispatch()
            assert seed.wait(timeout=10)
            assert seed.store.unfinished_rows() == []
        else:
            # Drain parent's notice for child turn 1 without running grandchild.
            parent_task = seed.store.next_queued(parent)
            if parent_task is not None:
                seed.run_turn(parent, parent_task)
            assert not grandchild_path.exists()
        assert "past_estimate_at" not in seed.services["subagents"].store.subagent(child)
    finally:
        seed.stop()
        seed.states.clear()
        seed.store.close()

    if mode == "missing_established":
        grandchild_path.unlink()
    elif mode == "damaged_suffix":
        with grandchild_path.open("ab") as stream:
            stream.write(b'{"broken":\n')

    parent_model = ScriptedModel([{"content": "Parent got final."}])
    child_model = ScriptedModel([
        {"content": "Healthy child final.", "prompt_tokens": 200, "completion_tokens": 50},
    ])
    live = offline_runtime({"Parent": parent_model, "Child": child_model})
    try:
        live.store.admit("child-turn-2", child, "user", "cli", {"text": "Finish and report."})
        with monkeypatch.context() as paused:
            paused.setattr(live, "wake", lambda *_: None)
            live.run_turn(child, live.store.next_queued(child))
        end = live.read_branch(child)[-1]
        assert end.entry.get("inbox") == "child-turn-2"
        assert end.entry.get("outcome") == "answered"
        assert live.store.deliveries(child, ["child-turn-2"]) == {"child-turn-2": "done"}
        assert live.store.session(child)["state"] == "idle"
        notice_id = f"subagent:{child}:{end.entry.id}"
        assert live.store.deliveries(parent, [notice_id]) == {notice_id: "queued"}
        row = live.store.query("SELECT payload FROM inbox WHERE id = ?", notice_id)[0]
        notice_text = json.loads(row["payload"])["text"]
        assert "Healthy child final." in notice_text
        if mode == "unstarted_control":
            assert "incomplete" not in notice_text
        else:
            assert "incomplete" in notice_text
        if mode == "missing_established":
            assert "580 weighted tokens" in notice_text
        elif mode == "damaged_suffix":
            assert "1,330 weighted tokens" in notice_text
    finally:
        live.stop()
        live.states.clear()
        live.store.close()


@pytest.mark.parametrize("order", ["middle_first", "grandchild_first"])
def test_three_level_snapshot_restore_reconciles_middle_in_both_iteration_orders(
    make_runtime, paths, tmp_path, monkeypatch, order,
):
    def offline_runtime(models):
        runtime = make_runtime(models)
        runtime.services["mcp_servers"].door = None
        return runtime

    snapshot = tmp_path / f"pre-turn-a-{order}.sqlite"
    seed = offline_runtime({
        "Root": ScriptedModel([
            {"content": "Root ready."},
            {"content": "Root got middle initial."},
        ]),
        "Middle": ScriptedModel([
            {"content": "Middle initial."},
            {"content": "Middle turn A answer."},
            {"content": "Middle turn B grandchild answer."},
        ]),
        "Grandchild": ScriptedModel([{"content": "Grandchild final answer."}]),
    })
    try:
        root = send(seed, "Root", msg_id="root-1")["session"]
        run_until_idle(seed)
        with monkeypatch.context() as paused:
            paused.setattr(seed, "wake", lambda *_: None)
            middle, problem = seed.services["subagents"].start(
                root, seed.live[root], "Run middle.", "fresh", "Middle", 1,
            )
            assert problem is None
            seed.run_turn(middle, seed.store.next_queued(middle))
        seed.dispatch()
        assert seed.wait(timeout=10)
        with monkeypatch.context() as paused:
            paused.setattr(seed, "wake", lambda *_: None)
            grandchild, problem = seed.services["subagents"].start(
                middle, seed.live[middle], "Run grandchild.", "fresh", "Grandchild", 2,
            )
        assert problem is None
        gc_task = seed.store.next_queued(grandchild)
        assert gc_task["status"] == "queued"

        # Queue Turn A on middle, then take a clean snapshot BEFORE Turn A or grandchild runs.
        seed.store.admit("middle-turn-a", middle, "user", "cli", {"text": "Run turn A."})
        mid_turn_a = seed.store.next_queued(middle)
        assert mid_turn_a["id"] == "middle-turn-a"

        src = sqlite3.connect(paths.db)
        dst = sqlite3.connect(snapshot)
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()

        # Live execution: middle finishes Turn A and reports notice_A to root,
        # THEN grandchild finishes giving middle Turn B which reports notice_B to root.
        with monkeypatch.context() as paused:
            paused.setattr(seed, "wake", lambda *_: None)
            seed.run_turn(middle, mid_turn_a)
            mid_end_a = seed.read_branch(middle)[-1]
            notice_a_id = f"subagent:{middle}:{mid_end_a.entry.id}"
            assert seed.store.deliveries(root, [notice_a_id]) == {notice_a_id: "queued"}

            seed.run_turn(grandchild, gc_task)
            gc_end = seed.read_branch(grandchild)[-1]
            gc_notice_id = f"subagent:{grandchild}:{gc_end.entry.id}"
            mid_turn_b = seed.store.next_queued(middle)
            assert mid_turn_b["id"] == gc_notice_id
            seed.run_turn(middle, mid_turn_b)
            mid_end_b = seed.read_branch(middle)[-1]
            notice_b_id = f"subagent:{middle}:{mid_end_b.entry.id}"

        live_root_notices = [
            (r["id"], json.loads(r["payload"])["text"])
            for r in seed.store.query(
                "SELECT id, payload FROM inbox WHERE session = ? AND id IN (?, ?) ORDER BY arrival",
                root, notice_a_id, notice_b_id,
            )
        ]
        assert [item[0] for item in live_root_notices] == [notice_a_id, notice_b_id]
        assert "Middle turn A answer." in live_root_notices[0][1]
        assert "Middle turn B grandchild answer." in live_root_notices[1][1]
    finally:
        seed.stop()
        seed.store.close()

    for suffix in ("", "-wal", "-shm"):
        candidate = paths.db.with_name(paths.db.name + suffix)
        candidate.unlink(missing_ok=True)
    paths.db.write_bytes(snapshot.read_bytes())

    root_model = ScriptedModel([
        {"content": "Root received notice A."},
        {"content": "Root received notice B."},
    ])
    for _ in range(2):
        middle_model = ScriptedModel([{"content": "Middle must not rerun."}])
        grandchild_model = ScriptedModel([{"content": "Grandchild must not rerun."}])
        boot = offline_runtime({
            "Root": root_model, "Middle": middle_model, "Grandchild": grandchild_model,
        })
        orig_sessions = boot.store.sessions
        ordered_ids = (
            [root, middle, grandchild] if order == "middle_first"
            else [root, grandchild, middle]
        )

        def ordered_sessions(*args, **kwargs):
            rows = orig_sessions(*args, **kwargs)
            rank = {sid: idx for idx, sid in enumerate(ordered_ids)}
            return sorted(rows, key=lambda r: rank.get(r["id"], len(rank)))

        monkeypatch.setattr(boot.store, "sessions", ordered_sessions)
        try:
            run_until_idle(boot)
            assert not boot.blocked
            assert boot.store.unfinished_rows() == []
            assert boot.store.deliveries(grandchild, [gc_task["id"]]) == {gc_task["id"]: "done"}
            assert boot.store.deliveries(middle, ["middle-turn-a", gc_notice_id]) == {
                "middle-turn-a": "done", gc_notice_id: "done",
            }
            assert boot.store.deliveries(root, [notice_a_id, notice_b_id]) == {
                notice_a_id: "done", notice_b_id: "done",
            }
            restored_notices = [
                (n.get("inbox"), n.get("text"))
                for n in notices(paths, root, subtools.UP)
                if n.get("inbox") in (notice_a_id, notice_b_id)
            ]
            assert restored_notices == live_root_notices
            assert middle_model.calls == []
            assert grandchild_model.calls == []
        finally:
            boot.stop()
            boot.store.close()


def test_two_turn_subagent_snapshot_restore_matches_both_receipts_and_usage(
    make_runtime, paths, tmp_path, monkeypatch,
):
    from core.loop import Session

    def offline_runtime(models):
        runtime = make_runtime(models)
        runtime.services["mcp_servers"].door = None
        return runtime

    snapshot = tmp_path / "pre-two-turn.sqlite"
    seed = offline_runtime({
        "Parent": ScriptedModel([{"content": "Parent ready."}]),
        "Child": ScriptedModel([
            {"content": "Turn 1 interim.", "prompt_tokens": 400, "completion_tokens": 50},
            {"content": "Turn 2 final.", "prompt_tokens": 600, "completion_tokens": 100},
        ]),
    })
    try:
        parent = send(seed, "Parent", msg_id="p-open")["session"]
        run_until_idle(seed)
        with monkeypatch.context() as paused:
            paused.setattr(seed, "wake", lambda *_: None)
            child, problem = seed.services["subagents"].start(
                parent, seed.live[parent], "Initial task.", "fresh", "Child", 1,
            )
        assert problem is None
        turn1_row = seed.store.next_queued(child)
        assert turn1_row["status"] == "queued"

        src = sqlite3.connect(paths.db)
        dst = sqlite3.connect(snapshot)
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()

        # Queue Turn 2 as a follow-up while Turn 1 runs (before Turn 1's turn_end is written).
        orig_record_turn_end = Session.record_turn_end

        def queue_turn2_before_end(self, turn):
            if turn.inbox == turn1_row["id"]:
                seed.store.admit(
                    "child-turn-2", child, "user", "cli",
                    {"text": "Follow-up task.", "follow_up": True},
                )
            return orig_record_turn_end(self, turn)

        with monkeypatch.context() as live_run:
            live_run.setattr(seed, "wake", lambda *_: None)
            live_run.setattr(Session, "record_turn_end", queue_turn2_before_end)
            seed.run_turn(child, turn1_row)
            turn2_row = seed.store.next_queued(child)
            assert turn2_row["id"] == "child-turn-2"
            seed.run_turn(child, turn2_row)

        live_rows = seed.store.query(
            "SELECT id, payload FROM inbox WHERE session = ? AND id LIKE ? ORDER BY arrival",
            parent, f"subagent:{child}:%",
        )
        assert len(live_rows) == 2
        first, second = (json.loads(row["payload"])["text"] for row in live_rows)
        assert "Turn 1 interim." in first and "Turn 2 final." not in first
        assert "Turn 2 final." in second and "Turn 1 interim." not in second
        assert "1,600 weighted tokens" in second
        assert "past_estimate_at" not in seed.services["subagents"].store.subagent(child)
    finally:
        seed.stop()
        seed.store.close()

    for suffix in ("", "-wal", "-shm"):
        candidate = paths.db.with_name(paths.db.name + suffix)
        candidate.unlink(missing_ok=True)
    paths.db.write_bytes(snapshot.read_bytes())

    child_model = ScriptedModel([{"content": "Child must not rerun."}])
    restored = offline_runtime({
        "Parent": ScriptedModel([{"content": "Unused."}]),
        "Child": child_model,
    })
    try:
        with monkeypatch.context() as paused:
            paused.setattr(restored, "dispatch", lambda *_: None)
            restored.start()
        restored_rows = restored.store.query(
            "SELECT id, payload FROM inbox WHERE session = ? AND id LIKE ? ORDER BY arrival",
            parent, f"subagent:{child}:%",
        )
        assert restored_rows == live_rows
        assert "past_estimate_at" not in restored.services["subagents"].store.subagent(child)
        assert child_model.calls == []
    finally:
        restored.stop()
        restored.store.close()


def test_same_second_descendant_reply_does_not_alter_restored_child_notice_or_estimate(
    make_runtime, paths, tmp_path, monkeypatch,
):
    def offline_runtime(models):
        runtime = make_runtime(models)
        runtime.services["mcp_servers"].door = None
        return runtime

    snapshot = tmp_path / "pre-same-second.sqlite"
    seed = offline_runtime({
        "Parent": ScriptedModel([{"content": "Parent ready."}]),
        "Child": ScriptedModel([
            {"content": "Child initial.", "prompt_tokens": 50, "completion_tokens": 10},
            {"content": "Child done under estimate.", "prompt_tokens": 80, "completion_tokens": 10},
        ]),
        "Grandchild": ScriptedModel([
            {"content": "Grandchild initial.", "prompt_tokens": 50, "completion_tokens": 10},
        ]),
    })
    try:
        parent = send(seed, "Parent", msg_id="p1")["session"]
        run_until_idle(seed)
        with monkeypatch.context() as paused:
            paused.setattr(seed, "wake", lambda *_: None)
            child, problem = seed.services["subagents"].start(
                parent, seed.live[parent], "Run child.", "fresh", "Child", 1,
            )
            assert problem is None
            seed.run_turn(child, seed.store.next_queued(child))
            grandchild, problem = seed.services["subagents"].start(
                child, seed.live[child], "Run grandchild.", "fresh", "Grandchild", 2,
            )
            assert problem is None
            seed.run_turn(grandchild, seed.store.next_queued(grandchild))
        # Drain initial notices on parent and leave child idle before Turn 2.
        with monkeypatch.context() as paused:
            paused.setattr(seed, "wake", lambda *_: None)
            seed.store.admit("child-turn-2", child, "user", "cli", {"text": "Finish now."})
        # Mark earlier grandchild notice done so child-turn-2 runs next cleanly.
        gc_end_1 = seed.read_branch(grandchild)[-1]
        seed.store.mark_steer_done(f"subagent:{grandchild}:{gc_end_1.entry.id}")
        child_task = seed.store.next_queued(child)
        assert child_task["id"] == "child-turn-2"

        src = sqlite3.connect(paths.db)
        dst = sqlite3.connect(snapshot)
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()

        with monkeypatch.context() as paused:
            paused.setattr(seed, "wake", lambda *_: None)
            seed.run_turn(child, child_task)

        child_end = seed.read_branch(child)[-1]
        notice_id = f"subagent:{child}:{child_end.entry.id}"
        live_row = seed.store.query("SELECT payload FROM inbox WHERE id = ?", notice_id)[0]
        live_text = json.loads(live_row["payload"])["text"]
        assert "Child done under estimate." in live_text
        assert "past_estimate_at" not in seed.services["subagents"].store.subagent(child)

        # Append a grandchild reply with the EXACT same ISO timestamp (same second) crossing 500 tokens.
        gc_log = seed.log(grandchild)
        gc_log.append("user", text="Late same-second work.", inbox="gc-late", source="cli", time=child_end.time)
        gc_log.append(
            "assistant", step=1, prompt_tokens=600, completion_tokens=50, time=child_end.time,
            entries=(entries.make("text", fields={"text": "Late reply."}),),
        )
        gc_log.append(
            "turn_end", inbox="gc-late", outcome="answered", answer="Late reply.",
            time=child_end.time, seconds=0.0, agent_seconds=0.0, wait_seconds=0.0,
        )
    finally:
        seed.stop()
        seed.states.clear()
        seed.store.close()

    for suffix in ("", "-wal", "-shm"):
        candidate = paths.db.with_name(paths.db.name + suffix)
        candidate.unlink(missing_ok=True)
    paths.db.write_bytes(snapshot.read_bytes())

    restored = offline_runtime({
        "Parent": ScriptedModel([{"content": "Unused."}]),
        "Child": ScriptedModel([{"content": "Child must not rerun."}]),
        "Grandchild": ScriptedModel([{"content": "Grandchild must not rerun."}]),
    })
    try:
        with monkeypatch.context() as paused:
            paused.setattr(restored, "dispatch", lambda *_: None)
            restored.start()
        restored_row = restored.store.query("SELECT payload FROM inbox WHERE id = ?", notice_id)[0]
        assert json.loads(restored_row["payload"])["text"] == live_text
        assert "past_estimate_at" not in restored.services["subagents"].store.subagent(child)
    finally:
        restored.stop()
        restored.store.close()


def test_damaged_descendant_clamps_unverified_minutes_in_parent_estimate(
    make_runtime, paths, monkeypatch,
):
    from core import timeline

    def offline_runtime(models):
        runtime = make_runtime(models)
        runtime.services["mcp_servers"].door = None
        return runtime

    seed = offline_runtime({
        "Parent": ScriptedModel([{"content": "Parent ready."}]),
        "Child": ScriptedModel([
            {"content": "Child initial.", "prompt_tokens": 10, "completion_tokens": 5},
        ]),
    })
    try:
        parent = send(seed, "Parent", msg_id="p1")["session"]
        run_until_idle(seed)
        with monkeypatch.context() as paused:
            paused.setattr(seed, "wake", lambda *_: None)
            child, problem = seed.services["subagents"].start(
                parent, seed.live[parent], "Run child.", "fresh", "Child", 1,
            )
            assert problem is None
            seed.run_turn(child, seed.store.next_queued(child))
            grandchild, problem = seed.services["subagents"].start(
                child, seed.live[child], "Run grandchild.", "fresh", "Grandchild", 2,
            )
            assert problem is None

        # Grandchild starts at 10:00:00, last readable record at 10:01:00, then malformed suffix.
        gc_log = seed.log(grandchild)
        gc_log.append("session", model="scripted", mode="workspace", time="2026-11-30T10:00:00-05:00")
        gc_log.append("user", text="Start work.", inbox="gc-t1", source="cli", time="2026-11-30T10:00:00-05:00")
        gc_log.append(
            "assistant", step=1, prompt_tokens=20, completion_tokens=5, time="2026-11-30T10:01:00-05:00",
            entries=(entries.make("text", fields={"text": "Working."}),),
        )
        with gc_log.path.open("ab") as stream:
            stream.write(b'{"broken":\n')
        seed.store.update_session(grandchild, log_seq=3)

        # Child finishes a short turn at 10:30:00 with a 5-minute estimate and no other work.
        child_log = seed.log(child)
        child_log.append("user", text="Finish.", inbox="child-t2", source="cli", time="2026-11-30T10:30:00-05:00")
        ending = {
            "inbox": "child-t2", "outcome": "answered", "answer": "Done quickly.",
            "time": "2026-11-30T10:30:00-05:00", "seconds": 1.0, "agent_seconds": 1.0, "wait_seconds": 0.0,
        }
        end = seed.turn_runner.write_terminal_record(child, child_log, ending)
        row = seed.services["subagents"].store.subagent(child)
        deliver = seed.services["subagents"].terminal_notice(child, row, child_log.branch(), end)
        assert deliver is not None
        seed.store.write(deliver)
        notice_id = f"subagent:{child}:{end.entry.id}"
        saved = seed.store.query("SELECT payload FROM inbox WHERE id = ?", notice_id)[0]
        notice_text = json.loads(saved["payload"])["text"]
        assert "incomplete" in notice_text
        assert "past the 5 min" not in notice_text
        assert "past_estimate_at" not in seed.services["subagents"].store.subagent(child)
    finally:
        seed.stop()
        seed.states.clear()
        seed.store.close()


@pytest.mark.parametrize("settlement", ["deny_resumption", "missing_workspace"])
def test_resumed_queued_subagent_with_saved_answer_delivers_parent_notice_and_respects_real_followups(
    make_runtime, paths, tmp_path, monkeypatch, settlement,
):
    from core.llm import ModelAuthorizationError

    def offline_runtime(models):
        runtime = make_runtime(models)
        runtime.services["mcp_servers"].door = None
        return runtime

    # (a) Resumed (status == 'queued') subagent with a saved final answer and NO other turn queued
    # (plus a stale queued reply_to row) persists action == "send" and delivers notice to parent.
    seed = offline_runtime({
        "Parent": ScriptedModel([{"content": "Parent ready."}]),
        "Child": ScriptedModel([]),
    })
    try:
        parent = send(seed, "Parent", msg_id="p1")["session"]
        run_until_idle(seed)
        with monkeypatch.context() as paused:
            paused.setattr(seed, "wake", lambda *_: None)
            child, problem = seed.services["subagents"].start(
                parent, seed.live[parent], "Produce answer.", "fresh", "Child", 1,
            )
        assert problem is None
        task = seed.store.next_queued(child)
        # Simulate a turn cut off after saving its final answer, resumed back to status == 'queued'.
        child_log = seed.log(child)
        child_log.append("session", model="scripted", mode="workspace")
        child_log.append("user", text="Produce answer.", inbox=task["id"], source="session")
        child_log.append(
            "assistant", step=1, prompt_tokens=30, completion_tokens=10,
            entries=(entries.make("text", fields={"text": "Saved child answer!"}),),
        )
        # Add a stale queued reply_to row to prove reply_to rows never suppress parent notices.
        seed.store.write(lambda db: db.execute(
            "INSERT INTO inbox (id, session, kind, source, payload, status, created_at) "
            "VALUES (?, ?, 'user', 'cli', ?, 'queued', ?)",
            ("stale-reply", child, json.dumps({"text": "yes", "reply_to": "ask-old"}), 1.0),
        ))
        seed.store.resume(task["arrival"], child)
        resumed_row = seed.store.next_queued(child)
        assert resumed_row["id"] == task["id"] and resumed_row["status"] == "queued"

        with monkeypatch.context() as settling:
            settling.setattr(seed, "wake", lambda *_: None)
            if settlement == "deny_resumption":
                settling.setattr(
                    seed.turn_runner, "harness_for_turn",
                    lambda *a, **kw: (_ for _ in ()).throw(ModelAuthorizationError("Account changed.")),
                )
            else:
                gone = tmp_path / f"gone-{settlement}"
                seed.store.update_session(child, workspace=str(gone))
            seed.run_turn(child, resumed_row)

        end = seed.read_branch(child)[-1]
        assert end.entry.get("outcome") == "answered"
        assert end.entry.get("answer") == "Saved child answer!"
        assert end.entry.get("terminal_notice")["action"] == "send"
        notice_id = f"subagent:{child}:{end.entry.id}"
        assert seed.store.deliveries(child, [task["id"]]) == {task["id"]: "done"}
        assert seed.store.deliveries(parent, [notice_id]) == {notice_id: "queued"}
        row = seed.store.query("SELECT payload FROM inbox WHERE id = ?", notice_id)[0]
        assert "Saved child answer!" in json.loads(row["payload"])["text"]

        # (b) Positive control: when a second distinct non-reply message IS queued beside the
        # resumed row, it still persists terminal_notice.action == "suppress".
        with monkeypatch.context() as paused:
            paused.setattr(seed, "wake", lambda *_: None)
            child2, problem = seed.services["subagents"].start(
                parent, seed.live[parent], "First task.", "fresh", "Child 2", 1,
            )
        assert problem is None
        task2 = seed.store.next_queued(child2)
        c2_log = seed.log(child2)
        c2_log.append("session", model="scripted", mode="workspace")
        c2_log.append("user", text="First task.", inbox=task2["id"], source="session")
        c2_log.append(
            "assistant", step=1, prompt_tokens=20, completion_tokens=5,
            entries=(entries.make("text", fields={"text": "Interim saved answer."}),),
        )
        seed.store.admit("distinct-followup", child2, "user", "cli", {"text": "Second task.", "follow_up": True})
        seed.store.resume(task2["arrival"], child2)
        resumed2 = seed.store.next_queued(child2)
        assert resumed2["id"] == task2["id"]
        with monkeypatch.context() as settling:
            settling.setattr(seed, "wake", lambda *_: None)
            if settlement == "deny_resumption":
                settling.setattr(
                    seed.turn_runner, "harness_for_turn",
                    lambda *a, **kw: (_ for _ in ()).throw(ModelAuthorizationError("Account changed.")),
                )
            else:
                seed.store.update_session(child2, workspace=str(tmp_path / f"gone2-{settlement}"))
            seed.run_turn(child2, resumed2)
        end2 = seed.read_branch(child2)[-1]
        assert end2.entry.get("outcome") == "answered"
        assert end2.entry.get("terminal_notice")["action"] == "send"
        marker = f"subagent:{child2}:{end2.entry.id}"
        assert seed.store.deliveries(parent, [marker]) == {marker: "queued"}
        assert "Interim saved answer." in json.loads(seed.store.inbox_row(marker)["payload"])["text"]
    finally:
        seed.stop()
        seed.states.clear()
        seed.store.close()


def test_followup_admitted_during_usage_scan_keeps_each_receipt_once(
    make_runtime, paths, tmp_path, monkeypatch,
):
    def offline_runtime(models):
        runtime = make_runtime(models)
        runtime.services["mcp_servers"].door = None
        return runtime

    snapshot = tmp_path / "pre-race.sqlite"
    seed = offline_runtime({
        "Parent": ScriptedModel([{"content": "Parent ready."}]),
        "Child": ScriptedModel([
            {"content": "Turn 1 interim.", "prompt_tokens": 50, "completion_tokens": 10},
            {"content": "Turn 2 final.", "prompt_tokens": 60, "completion_tokens": 10},
        ]),
    })
    try:
        parent = send(seed, "Parent", msg_id="p1")["session"]
        run_until_idle(seed)
        with monkeypatch.context() as paused:
            paused.setattr(seed, "wake", lambda *_: None)
            child, problem = seed.services["subagents"].start(
                parent, seed.live[parent], "Initial task.", "fresh", "Child", 1,
            )
        assert problem is None
        t1_row = seed.store.next_queued(child)

        src = sqlite3.connect(paths.db)
        dst = sqlite3.connect(snapshot)
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()

        # Admit Turn 2 AFTER subtree_use_report starts and BEFORE turn_end is appended!
        sub_service = seed.services["subagents"]
        real_report = sub_service.subtree_use_report
        injected = False

        def admit_during_usage_scan(*args, **kwargs):
            nonlocal injected
            result = real_report(*args, **kwargs)
            if not injected and args and args[0] == child:
                injected = True
                seed.store.admit(
                    "late-followup", child, "user", "cli",
                    {"text": "Final task.", "follow_up": True},
                )
            return result

        with monkeypatch.context() as live_run:
            live_run.setattr(seed, "wake", lambda *_: None)
            live_run.setattr(sub_service, "subtree_use_report", admit_during_usage_scan)
            seed.run_turn(child, t1_row)
            t2_row = seed.store.next_queued(child)
            assert t2_row["id"] == "late-followup"
            seed.run_turn(child, t2_row)

        assert injected
        live_rows = seed.store.query(
            "SELECT id, payload FROM inbox WHERE session = ? AND id LIKE ? ORDER BY arrival",
            parent, f"subagent:{child}:%",
        )
        assert len(live_rows) == 2
        first, second = (json.loads(row["payload"])["text"] for row in live_rows)
        assert "Turn 1 interim." in first and "Turn 2 final." not in first
        assert "Turn 2 final." in second and "Turn 1 interim." not in second
    finally:
        seed.stop()
        seed.store.close()

    for suffix in ("", "-wal", "-shm"):
        candidate = paths.db.with_name(paths.db.name + suffix)
        candidate.unlink(missing_ok=True)
    paths.db.write_bytes(snapshot.read_bytes())

    restored = offline_runtime({
        "Parent": ScriptedModel([{"content": "Unused."}]),
        "Child": ScriptedModel([{"content": "Must not rerun."}]),
    })
    try:
        with monkeypatch.context() as paused:
            paused.setattr(restored, "dispatch", lambda *_: None)
            restored.start()
        restored_rows = restored.store.query(
            "SELECT id, payload FROM inbox WHERE session = ? AND id LIKE ? ORDER BY arrival",
            parent, f"subagent:{child}:%",
        )
        assert restored_rows == live_rows
    finally:
        restored.stop()
        restored.store.close()


def test_cold_recovered_quota_stop_via_repair_writer_matches_live_after_same_second_grandchild_reply(
    make_runtime, paths, tmp_path, monkeypatch,
):
    def offline_runtime(models):
        runtime = make_runtime(models)
        runtime.services["mcp_servers"].door = None
        return runtime

    snapshot = tmp_path / "pre-cold-quota.sqlite"
    seed = offline_runtime({
        "Parent": ScriptedModel([{"content": "Parent ready."}]),
        "Child": ScriptedModel([{"content": "Child initial."}]),
        "Grandchild": ScriptedModel([{"content": "Grandchild initial.", "prompt_tokens": 40, "completion_tokens": 10}]),
    })
    try:
        parent = send(seed, "Parent", msg_id="p1")["session"]
        run_until_idle(seed)
        with monkeypatch.context() as paused:
            paused.setattr(seed, "wake", lambda *_: None)
            child, problem = seed.services["subagents"].start(
                parent, seed.live[parent], "Run child.", "fresh", "Child", 1,
            )
            assert problem is None
            seed.run_turn(child, seed.store.next_queued(child))
            grandchild, problem = seed.services["subagents"].start(
                child, seed.live[child], "Run grandchild.", "fresh", "Grandchild", 2,
            )
            assert problem is None
            seed.run_turn(grandchild, seed.store.next_queued(grandchild))
        gc_end_1 = seed.read_branch(grandchild)[-1]
        seed.store.mark_steer_done(f"subagent:{grandchild}:{gc_end_1.entry.id}")
        seed.store.admit("child-quota-turn", child, "user", "cli", {"text": "Compact and fail."})
        q_row = seed.store.next_queued(child)
        seed.store.begin(q_row["arrival"], child)
        child_log = seed.log(child)
        child_log.append("user", text="Compact and fail.", inbox=q_row["id"], source="cli")
        failure = entries.root(
            "compaction_failed", "system", reason="line", stop_outcome="quota_exhausted",
            model_failure={"provider_code": "insufficient_quota", "message": "Quota reached."},
        )
        child_log.append(failure)

        src = sqlite3.connect(paths.db)
        dst = sqlite3.connect(snapshot)
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()
    finally:
        seed.stop()
        seed.states.clear()
        seed.store.close()

    # Cold boot settles the recorded quota stop through repair_writer (state.harness is None).
    cold = offline_runtime({"Parent": ScriptedModel([]), "Child": ScriptedModel([])})
    try:
        with monkeypatch.context() as paused:
            paused.setattr(cold, "dispatch", lambda *_: None)
            cold.start()
        end = cold.read_branch(child)[-1]
        assert end.entry.get("outcome") == "quota_exhausted"
        assert end.entry.get("terminal_notice")["action"] == "send"
        notice_id = f"subagent:{child}:{end.entry.id}"
        live_row = cold.store.query("SELECT payload FROM inbox WHERE id = ?", notice_id)[0]
        live_text = json.loads(live_row["payload"])["text"]
        assert "past_estimate_at" not in cold.services["subagents"].store.subagent(child)

        # Append a same-second grandchild reply that would cross the 500-token estimate if re-read.
        gc_log = cold.log(grandchild)
        gc_log.append("user", text="Late same-second.", inbox="gc-late", source="cli", time=end.time)
        gc_log.append(
            "assistant", step=1, prompt_tokens=700, completion_tokens=50, time=end.time,
            entries=(entries.make("text", fields={"text": "Late."}),),
        )
        gc_log.append(
            "turn_end", inbox="gc-late", outcome="answered", answer="Late.",
            time=end.time, seconds=0.0, agent_seconds=0.0, wait_seconds=0.0,
        )
    finally:
        cold.stop()
        cold.states.clear()
        cold.store.close()

    for suffix in ("", "-wal", "-shm"):
        candidate = paths.db.with_name(paths.db.name + suffix)
        candidate.unlink(missing_ok=True)
    paths.db.write_bytes(snapshot.read_bytes())

    restored = offline_runtime({"Parent": ScriptedModel([]), "Child": ScriptedModel([])})
    try:
        with monkeypatch.context() as paused:
            paused.setattr(restored, "dispatch", lambda *_: None)
            restored.start()
        restored_row = restored.store.query("SELECT payload FROM inbox WHERE id = ?", notice_id)[0]
        assert json.loads(restored_row["payload"])["text"] == live_text
        assert "past_estimate_at" not in restored.services["subagents"].store.subagent(child)
    finally:
        restored.stop()
        restored.store.close()


def test_child_rename_after_pre_delivery_snapshot_preserves_exact_notice_payload_on_restore(
    make_runtime, paths, tmp_path, monkeypatch,
):
    def offline_runtime(models):
        runtime = make_runtime(models)
        runtime.services["mcp_servers"].door = None
        return runtime

    snapshot = tmp_path / "pre-rename.sqlite"
    seed = offline_runtime({
        "Parent": ScriptedModel([{"content": "Parent ready."}]),
        "Original Title": ScriptedModel([{"content": "Child answer."}]),
        "Renamed Title": ScriptedModel([{"content": "Child answer."}]),
    })
    try:
        parent = send(seed, "Parent", msg_id="p1")["session"]
        run_until_idle(seed)
        with monkeypatch.context() as paused:
            paused.setattr(seed, "wake", lambda *_: None)
            child, problem = seed.services["subagents"].start(
                parent, seed.live[parent], "Do work.", "fresh", "Original Title", 1,
            )
        assert problem is None
        task = seed.store.next_queued(child)

        # Take SQLite backup BEFORE rename & delivery.
        src = sqlite3.connect(paths.db)
        dst = sqlite3.connect(snapshot)
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()

        # Rename child, then complete child turn live.
        seed.store.update_session(child, title="Renamed Title")
        with monkeypatch.context() as paused:
            paused.setattr(seed, "wake", lambda *_: None)
            seed.run_turn(child, task)
        end = seed.read_branch(child)[-1]
        assert end.entry.get("terminal_notice")["title"] == "Renamed Title"
        notice_id = f"subagent:{child}:{end.entry.id}"
        live_row = seed.store.query("SELECT payload FROM inbox WHERE id = ?", notice_id)[0]
        live_text = json.loads(live_row["payload"])["text"]
        assert "Renamed Title" in live_text
    finally:
        seed.stop()
        seed.store.close()

    for suffix in ("", "-wal", "-shm"):
        candidate = paths.db.with_name(paths.db.name + suffix)
        candidate.unlink(missing_ok=True)
    paths.db.write_bytes(snapshot.read_bytes())

    restored = offline_runtime({"Parent": ScriptedModel([]), "Original Title": ScriptedModel([])})
    try:
        assert restored.store.session(child)["title"] == "Original Title"
        with monkeypatch.context() as paused:
            paused.setattr(restored, "dispatch", lambda *_: None)
            restored.start()
        restored_row = restored.store.query("SELECT payload FROM inbox WHERE id = ?", notice_id)[0]
        assert json.loads(restored_row["payload"])["text"] == live_text
    finally:
        restored.stop()
        restored.store.close()


def test_rows_check_matches_pre_receipt_settled_child_and_user_fork(
    make_runtime, paths, monkeypatch,
):
    from dev import rows_check
    from server.main import build_runtime

    seed = make_runtime({
        "Parent": ScriptedModel([
            {"content": "Parent ready."},
            {"content": "Parent got child."},
        ]),
        "Child": ScriptedModel([{"content": "Child done."}]),
        "User Fork": ScriptedModel([{"content": "Fork turn done."}]),
    })
    seed.services["mcp_servers"].door = None
    try:
        parent = send(seed, "Parent", msg_id="p1")["session"]
        run_until_idle(seed)
        child, problem = seed.services["subagents"].start(
            parent, seed.live[parent], "Do work.", "fresh", "Child", 1,
        )
        assert problem is None
        run_until_idle(seed)
        # Simulate a pre-turn_receipts settled child database row.
        seed.store.write(lambda db: db.execute("DELETE FROM turn_receipts WHERE session = ?", (child,)))
        assert seed.store.query("SELECT id FROM turn_receipts WHERE session = ?", child) == []

        # Create a user fork with a completed turn.
        fork = seed.fork_finished(parent, "User Fork", "cli")
        send(seed, "Fork task.", session=fork, msg_id="fork-t1")
        run_until_idle(seed)
        assert seed.tracks_receipts(fork) is False
        assert seed.tracks_receipts(child) is True
    finally:
        seed.stop()
        seed.store.close()

    def build_check_runtime(copy_paths):
        rt = build_runtime(copy_paths, model="scripted", mcp_servers=None)
        rt.services["mcp_servers"].door = None
        return rt

    assert rows_check.differences(paths, build_check_runtime) == []


@pytest.fixture
def child_terminal(make_runtime):
    runtime = make_runtime({
        "Parent": ScriptedModel([{"content": "Parent ready."}]),
    })
    runtime.services["mcp_servers"].door = None
    try:
        parent = send(runtime, "Parent", msg_id="p1")["session"]
        runtime.run_turn(parent, runtime.store.next_queued(parent))
        child, problem = runtime.services["subagents"].start(
            parent, runtime.live[parent], "Do work.", "fresh", "Child", 1,
        )
        assert problem is None
        task = runtime.store.next_queued(child)
        runtime.store.begin(task["arrival"], child)
        log = runtime.log(child)
        log.append("session", model="scripted", mode="workspace")
        log.append("user", text="Do work.", inbox=task["id"], source="session")
        log.append("assistant", step=1, entries=(entries.make("text", fields={"text": "First answer."}),))
        ending = {
            "inbox": task["id"], "outcome": "answered", "answer": "First answer.",
            "seconds": 0.0, "agent_seconds": 0.0, "wait_seconds": 0.0,
        }
        yield runtime, parent, child, log, ending
    finally:
        runtime.stop()
        runtime.store.close()


@pytest.mark.parametrize("settlement", ["delivered", "done", "absent"])
def test_rebuild_only_delivers_an_unsettled_child_report(child_terminal, monkeypatch, settlement):
    runtime, parent, child, log, ending = child_terminal
    monkeypatch.setattr(runtime, "wake", lambda *_: None)
    end = log.append("turn_end", **ending)
    assert "terminal_notice" not in end.entry.fields
    assert runtime.store.session(child)["end_seq"] == end.seq
    if settlement != "delivered":
        task, = runtime.store.rows(child)
        runtime.store.finish(task["arrival"], child, "idle", end.seq)
        if settlement == "absent":
            runtime.store.write(lambda db: db.execute("DELETE FROM inbox WHERE session=?", (child,)))
    # Losing the projection cursor alone does not make an old report pending.
    runtime.store.update_session(child, log_seq=0)
    previous = runtime.store.rows(parent)
    runtime.rebuild_ahead()
    receipts = runtime.store.query("SELECT id FROM turn_receipts WHERE session=?", child)
    if settlement == "delivered":
        assert receipts == [{"id": end.entry.id}]
        notice, = runtime.store.rows(parent)[len(previous):]
        assert notice["id"] == f"subagent:{child}:{end.entry.id}"
        assert notice["status"] == "queued"
    else:
        assert runtime.store.rows(parent) == previous
        assert receipts == []
    assert runtime.store.session(child)["log_seq"] == end.seq


def test_terminal_append_runs_off_writer_and_allows_unrelated_commit(child_terminal, monkeypatch):
    runtime, parent, child, log, ending = child_terminal
    appending = threading.Event()
    release_append = threading.Event()
    append_threads = []
    append = log.append

    def pause_append(*args, **kwargs):
        append_threads.append(threading.current_thread())
        appending.set()
        assert release_append.wait(timeout=3)
        return append(*args, **kwargs)

    monkeypatch.setattr(log, "append", pause_append)
    with ThreadPoolExecutor(2) as threads:
        terminal = threads.submit(runtime.turn_runner.write_terminal_record, child, log, ending)
        try:
            assert appending.wait(timeout=2)
            append_thread, = append_threads
            assert append_thread is not runtime.store.writer.thread
            unrelated = threads.submit(runtime.store.update_session, parent, archived=1)
            unrelated.result(timeout=2)
            assert runtime.store.session(parent)["archived"] == 1
        finally:
            release_append.set()
        assert terminal.result(timeout=2) == log.records()[-1]


@pytest.mark.parametrize("change", ["followup", "rename"])
def test_terminal_snapshot_waits_for_the_sessions_admission_or_rename_commit(
    child_terminal, monkeypatch, change,
):
    runtime, _, child, log, ending = child_terminal
    before_commit = threading.Event()
    release_commit = threading.Event()
    terminal_ready = threading.Event()
    appending = threading.Event()
    writer = runtime.store.writer
    take_batch = writer.take_batch
    prepare = runtime.prepare_turn_end_fields
    append = log.append

    def pause_first_commit(batch):
        result = take_batch(batch)
        if not before_commit.is_set():
            before_commit.set()
            assert release_commit.wait(timeout=3)
        return result

    def prepared(*args, **kwargs):
        result = prepare(*args, **kwargs)
        terminal_ready.set()
        return result

    def append_terminal(*args, **kwargs):
        appending.set()
        return append(*args, **kwargs)

    monkeypatch.setattr(writer, "take_batch", pause_first_commit)
    monkeypatch.setattr(runtime, "prepare_turn_end_fields", prepared)
    monkeypatch.setattr(log, "append", append_terminal)
    with ThreadPoolExecutor(2) as threads:
        if change == "followup":
            update = threads.submit(send, runtime, "Keep going.", session=child, msg_id="followup")
        else:
            update = threads.submit(runtime.rename, child, "Renamed Title")
        try:
            assert before_commit.wait(timeout=2)
            assert runtime.state(child).lock.locked()
            assert runtime.store.deliveries(child, ["followup"]) == {}
            assert runtime.store.session(child)["title"] == "Child"
            terminal = threads.submit(runtime.turn_runner.write_terminal_record, child, log, ending)
            assert terminal_ready.wait(timeout=2)
            assert not appending.wait(timeout=0.05)
        finally:
            release_commit.set()
        update.result(timeout=2)
        end = terminal.result(timeout=2)
    notice = end.entry.get("terminal_notice")
    if change == "followup":
        assert runtime.store.deliveries(child, ["followup"]) == {"followup": "queued"}
        assert notice["action"] == "send" and notice["title"] == "Child"
    else:
        assert runtime.store.session(child)["title"] == "Renamed Title"
        assert notice["action"] == "send" and notice["title"] == "Renamed Title"


def test_terminal_snapshot_ignores_a_followup_in_a_transaction_that_rolls_back(
    child_terminal, monkeypatch,
):
    runtime, _, child, log, ending = child_terminal
    inserted = threading.Event()
    release_writer = threading.Event()
    appended = threading.Event()
    terminal_records = []
    append = log.append

    def uncommitted_followup(db):
        admitted, _ = runtime.store.admit("uncommitted", child, "user", "cli", {"text": "Keep going."})
        assert admitted and runtime.store.has_queued_turn_after(child, ending["inbox"], db=db)
        inserted.set()
        assert release_writer.wait(timeout=3)
        raise RuntimeError("roll back the follow-up")

    def observe_append(*args, **kwargs):
        record = append(*args, **kwargs)
        terminal_records.append(record)
        appended.set()
        return record

    monkeypatch.setattr(log, "append", observe_append)
    with ThreadPoolExecutor(2) as threads:
        writer = threads.submit(runtime.store.write, uncommitted_followup)
        try:
            assert inserted.wait(timeout=2)
            terminal = threads.submit(runtime.turn_runner.write_terminal_record, child, log, ending)
            assert appended.wait(timeout=2)
            record, = terminal_records
            assert record.entry.get("terminal_notice")["action"] == "send"
        finally:
            release_writer.set()
        with pytest.raises(RuntimeError, match="roll back the follow-up"):
            writer.result(timeout=2)
        assert terminal.result(timeout=2) == log.records()[-1] == record
    assert runtime.store.deliveries(child, ["uncommitted"]) == {}


def test_child_terminal_publication_stays_ordered_with_concurrent_side_record(
    make_runtime, paths, monkeypatch,
):
    import threading

    runtime = make_runtime({
        "Parent": ScriptedModel([{"content": "Parent ready."}, {"content": "Parent got notice."}]),
        "Child": ScriptedModel([{"content": "Child answer."}]),
    })
    runtime.services["mcp_servers"].door = None
    try:
        parent = send(runtime, "Parent", msg_id="p1")["session"]
        run_until_idle(runtime)
        with monkeypatch.context() as paused:
            paused.setattr(runtime, "wake", lambda *_: None)
            child, problem = runtime.services["subagents"].start(
                parent, runtime.live[parent], "Do work.", "fresh", "Child", 1,
            )
        assert problem is None

        token, watcher = runtime.subscribe(child)
        published_seqs = []
        turn_end_publishing = threading.Event()
        release_turn_end = threading.Event()
        side_started = threading.Event()
        side_finished = threading.Event()
        side_record = []

        real_publish = runtime.publish

        def slow_publish(sid, event):
            if sid == child and "record" in event and entries.has(event["record"].entry, "turn_end"):
                turn_end_publishing.set()
                assert release_turn_end.wait(timeout=5)
            return real_publish(sid, event)

        monkeypatch.setattr(runtime, "publish", slow_publish)

        # Dispatch child through the real runner thread so state.runner and state.harness are active.
        runtime.dispatch(child)
        assert turn_end_publishing.wait(timeout=5)

        def append_side():
            side_started.set()
            note = entries.root("note", "system", fields={"kind": "side", "text": "Concurrent side note."})
            rec = runtime.append_side_record(child, note)
            side_record.append(rec)
            side_finished.set()

        side_thread = threading.Thread(target=append_side)
        side_thread.start()
        assert side_started.wait(timeout=5)
        time.sleep(0.05)
        # Side record must wait until turn_end finishes publishing under log._publish_lock.
        assert not side_finished.is_set()

        release_turn_end.set()
        assert runtime.wait(timeout=5)
        side_thread.join(timeout=5)
        assert side_finished.is_set() and len(side_record) == 1

        for event in watcher.take(timeout=0):
            if "record" in event:
                published_seqs.append((event["record"].seq, event["record"].entry.type))
        runtime.unsubscribe(child, token)
        disk_records = runtime.log(child).records()
        turn_end_rec = next(r for r in disk_records if entries.has(r.entry, "turn_end"))
        side_rec = side_record[0]
        assert side_rec.seq == turn_end_rec.seq + 1
        pair = [item for item in published_seqs if item[0] in (turn_end_rec.seq, side_rec.seq)]
        assert pair == [(turn_end_rec.seq, turn_end_rec.entry.type), (side_rec.seq, side_rec.entry.type)]
    finally:
        runtime.stop()
        runtime.states.clear()
        runtime.store.close()


def write_child_log(runtime, child, lines, **header_fields):
    log = runtime.log(child)
    row = runtime.store.session(child)
    settings = {name: row[name] for name in ("model", "mode", "workspace", "confinement")}
    log.append("session", time=lines[0]["entry"]["created_at"], settings=settings,
               model=row["model"], mode=row["mode"], **header_fields)
    with log.path.open("ab") as stream:
        for line in lines:
            stream.write(json.dumps({**line, "seq": line["seq"] + 1}).encode() + b"\n")
    return log.path


def test_child_keeps_terminal_ids_and_deduplicates_notices_on_reopen(
    make_runtime, paths, tmp_path, monkeypatch,
):
    def offline_runtime(models):
        runtime = make_runtime(models)
        runtime.services["mcp_servers"].door = None
        return runtime

    snapshot = tmp_path / "before-retry.sqlite"
    seed = offline_runtime({
        "Parent": ScriptedModel([{"content": "Parent ready."}]),
        "Child": ScriptedModel([{"content": "Retry answer."}]),
    })
    try:
        parent = send(seed, "Parent", msg_id="p1")["session"]
        run_until_idle(seed)
        with monkeypatch.context() as paused:
            paused.setattr(seed, "wake", lambda *_: None)
            child, problem = seed.services["subagents"].start(
                parent, seed.live[parent], "Retry task.", "fresh", "Child", 1,
            )
        assert problem is None
        first_task = seed.store.next_queued(child)

        # Simulate a failed first child turn whose terminal entry already has an ID.
        user_line = {
            "seq": 1,
            "entry": {
                "type": "chat/user_message", "id": "original-user-1", "origin": "user",
                "created_at": "2026-10-27T12:00:00+00:00",
                "fields": {"inbox": first_task["id"], "source": "session", "text": "Retry task."},
            },
        }
        notice_snapshot = {
            "action": "send",
            "title": "Child",
            "use": {
                "seconds": 0.0, "weighted_tokens": 0,
                "prompt_tokens": 0, "cached_tokens": 0, "completion_tokens": 0, "dollars": 0.0,
            },
            "incomplete": False,
        }
        end_line = {
            "seq": 2,
            "entry": {
                "type": "sessions/turn_end", "id": "original-child-terminal", "origin": "system",
                "created_at": "2026-10-27T12:00:01+00:00",
                "fields": {
                    "inbox": first_task["id"], "outcome": "failed", "detail": "workspace missing",
                    "seconds": 0.0, "agent_seconds": 0.0, "wait_seconds": 0.0,
                    "terminal_notice": notice_snapshot,
                },
            },
        }
        write_child_log(seed, child, [user_line, end_line])
        preview = seed.read_records(child)
        preview_end = next(r for r in preview if entries.has(r.entry, "turn_end"))
        assert preview_end.entry.id == "original-child-terminal"

        # Settle the first task, queue a retry, and save this point in SQLite.
        seed.store.mark_steer_done(first_task["id"])
        seed.store.admit("retry-task", child, "user", "session", {"text": "Try again."})
        retry_row = seed.store.next_queued(child)

        src = sqlite3.connect(paths.db)
        dst = sqlite3.connect(snapshot)
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()

        with monkeypatch.context() as paused:
            paused.setattr(seed, "wake", lambda *_: None)
            seed.run_turn(child, retry_row)

        ends = [r for r in seed.read_branch(child) if entries.has(r.entry, "turn_end")]
        assert len(ends) == 2
        assert ends[0].entry.id == "original-child-terminal"
        assert ends[0].entry.get("terminal_notice")["title"] == "Child"
        assert ends[1].entry.get("outcome") == "answered"
        second_end_id = ends[1].entry.id
    finally:
        seed.stop()
        seed.states.clear()
        seed.store.close()

    # Restore SQLite and boot. Each terminal entry still yields one notice.
    for suffix in ("", "-wal", "-shm"):
        candidate = paths.db.with_name(paths.db.name + suffix)
        candidate.unlink(missing_ok=True)
    paths.db.write_bytes(snapshot.read_bytes())

    restored = offline_runtime({
        "Parent": ScriptedModel([]),
        "Child": ScriptedModel([]),
    })
    try:
        with monkeypatch.context() as paused:
            paused.setattr(restored, "dispatch", lambda *_: None)
            restored.start()
        notice_ids = [
            row["id"] for row in restored.store.rows(parent)
            if row["id"].startswith(f"subagent:{child}:")
        ]
        assert notice_ids == [
            f"subagent:{child}:original-child-terminal",
            f"subagent:{child}:{second_end_id}",
        ]
    finally:
        restored.stop()
        restored.store.close()


def test_deny_resumption_preserves_publication_order_with_concurrent_side_record(
    make_runtime, paths, monkeypatch,
):
    import threading
    from core.llm import ModelAuthorizationError

    runtime = make_runtime({
        "Parent": ScriptedModel([{"content": "Parent ready."}, {"content": "Parent got denial."}]),
        "Child": ScriptedModel([{"tools": [("run_command", {"command": "touch x"})]}]),
    })
    runtime.services["mcp_servers"].door = None
    try:
        parent = send(runtime, "Parent", msg_id="p1")["session"]
        run_until_idle(runtime)
        with monkeypatch.context() as paused:
            paused.setattr(runtime, "wake", lambda *_: None)
            child, problem = runtime.services["subagents"].start(
                parent, runtime.live[parent], "Run tool.", "fresh", "Child", 1,
            )
        assert problem is None

        # Park the child with a warm active harness.
        task = runtime.store.next_queued(child)
        harness = runtime.harness(child)
        runtime.store.begin(task["arrival"], child)
        harness.open_turn("Run tool.", inbox=task["id"], source="session")
        ask_rec = harness.write(
            "ask", ask="ask-child-1", step=1, tool="run_command", command="touch x",
            why="Needs approval.", reason="touch x", notes={"before_model": True},
        )
        runtime.store.park(child, ask_rec, task["id"])
        assert runtime.store.open_ask(child)["id"] == "ask-child-1"

        # Admit a reply that triggers ModelAuthorizationError -> deny_resumption.
        with monkeypatch.context() as paused:
            paused.setattr(runtime, "wake", lambda *_: None)
            replied = send(
                runtime, "yes", session=child, msg_id="reply-deny",
                reply_to="ask-child-1", choice="yes",
            )
        assert replied["admitted"], replied
        token, watcher = runtime.subscribe(child)

        from server import turn_runner as turn_runner_mod

        entered_write = threading.Event()
        entered_side = threading.Event()
        side_waiting = threading.Event()
        release_write = threading.Event()
        side_finished = threading.Event()
        side_record = []
        side_thread = None

        real_write_terminal = runtime.turn_runner.write_terminal_record
        real_side_record = runtime.turn_runner._side_record
        real_sleep = turn_runner_mod.time.sleep

        def pause_after_write(sid, log, ending, **kwargs):
            rec = real_write_terminal(sid, log, ending, **kwargs)
            if sid == child:
                entered_write.set()
                assert release_write.wait(timeout=5)
            return rec

        def track_side_record(sid, entry, timeout):
            if sid == child:
                entered_side.set()
            return real_side_record(sid, entry, timeout)

        def track_side_wait(seconds):
            if side_thread is not None and threading.current_thread() is side_thread:
                side_waiting.set()
            return real_sleep(seconds)

        def deny_reply(*_args, **_kwargs):
            raise ModelAuthorizationError("Account switched.")

        monkeypatch.setattr(runtime, "reply_step", deny_reply)
        monkeypatch.setattr(runtime.turn_runner, "write_terminal_record", pause_after_write)
        monkeypatch.setattr(runtime.turn_runner, "_side_record", track_side_record)
        monkeypatch.setattr(turn_runner_mod.time, "sleep", track_side_wait)

        runtime.dispatch(child)
        assert entered_write.wait(timeout=5)

        def append_side():
            note = entries.root("note", "system", fields={"kind": "side", "text": "Side after deny."})
            rec = runtime.append_side_record(child, note)
            side_record.append(rec)
            side_finished.set()

        side_thread = threading.Thread(target=append_side)
        side_thread.start()
        assert entered_side.wait(timeout=5)
        assert side_waiting.wait(timeout=5)
        # Because deny_resumption cleared state.harness before writing turn_end, append_side_record
        # enters _side_record and waits instead of jumping ahead of project_terminal's publish.
        assert not side_finished.is_set()

        release_write.set()
        assert runtime.wait(timeout=5)
        side_thread.join(timeout=5)
        assert side_finished.is_set() and len(side_record) == 1

        published_seqs = [
            (ev["record"].seq, ev["record"].entry.type)
            for ev in watcher.take(timeout=0) if "record" in ev
        ]
        runtime.unsubscribe(child, token)
        disk_records = runtime.log(child).records()
        turn_end_rec = next(r for r in disk_records if entries.has(r.entry, "turn_end"))
        side_rec = side_record[0]
        assert side_rec.seq == turn_end_rec.seq + 1
        pair = [item for item in published_seqs if item[0] in (turn_end_rec.seq, side_rec.seq)]
        assert pair == [(turn_end_rec.seq, turn_end_rec.entry.type), (side_rec.seq, side_rec.entry.type)]
    finally:
        runtime.stop()
        runtime.states.clear()
        runtime.store.close()


def test_readonly_readers_report_damaged_usage(
    make_runtime, paths, monkeypatch,
):
    def offline_runtime(models):
        runtime = make_runtime(models)
        runtime.services["mcp_servers"].door = None
        return runtime

    seed = offline_runtime({
        "Parent": ScriptedModel([{"content": "Parent ready."}]),
        "Child": ScriptedModel([]),
    })
    try:
        parent = send(seed, "Parent", msg_id="p1")["session"]
        run_until_idle(seed)
        with monkeypatch.context() as paused:
            paused.setattr(seed, "wake", lambda *_: None)
            child, problem = seed.services["subagents"].start(
                parent, seed.live[parent], "First task.", "fresh", "Child", 1,
            )
        assert problem is None
        first_task = seed.store.next_queued(child)
        seed.store.finish(first_task["arrival"], child, "failed", 3)
        seed.store.write(
            lambda db: db.execute(
                "INSERT INTO turn_receipts (session, id) VALUES (?, ?)",
                (child, "original-child-terminal"),
            )
        )
        user_line = {
            "seq": 1,
            "entry": {
                "type": "chat/user_message", "id": "original-user-1", "origin": "user",
                "created_at": "2026-10-27T12:00:00+00:00",
                "fields": {"inbox": first_task["id"], "source": "session", "text": "First task."},
            },
        }
        end_line = {
            "seq": 2,
            "entry": {
                "type": "sessions/turn_end", "id": "original-child-terminal", "origin": "system",
                "created_at": "2026-10-27T12:00:01+00:00",
                "fields": {
                    "inbox": first_task["id"], "outcome": "failed", "detail": "workspace missing",
                    "seconds": 9.0, "agent_seconds": 9.0, "wait_seconds": 0.0,
                    "terminal_notice": {
                        "action": "send", "title": "Child",
                        "use": {
                            "seconds": 9.0, "weighted_tokens": 0,
                            "prompt_tokens": 0, "cached_tokens": 0, "completion_tokens": 0, "dollars": 0.0,
                        },
                        "incomplete": False,
                    },
                },
            },
        }
        child_path = write_child_log(seed, child, [user_line, end_line])
        original_bytes = child_path.read_bytes()

        # An idle session can have a damaged log without an owning turn.
        damaged_sid = seed.start_session({
            "title": "Damaged log", "source": "cli", "mode": "workspace", "network": "on",
        })
        damaged_log = seed.log(damaged_sid)
        damaged_log.append("session", model="scripted", mode="workspace",
                           settings={"network": "on"}, time="2026-10-27T12:00:00+00:00")
        with damaged_log.path.open("ab") as stream:
            stream.write(b"not json\n")
        damaged_bytes = damaged_log.path.read_bytes()
    finally:
        seed.stop()
        seed.states.clear()
        seed.store.close()

    cold = offline_runtime({"Parent": ScriptedModel([]), "Child": ScriptedModel([])})
    try:
        import socket
        import threading
        from components.usage.spend import log_use_report
        from server.server import Server

        with monkeypatch.context() as paused:
            paused.setattr(cold, "dispatch", lambda *_: None)
            cold.start()

        branch = cold.read_branch(child)
        assert branch[-1].entry.id == "original-child-terminal"
        assert branch[-1].entry.get("terminal_notice")["title"] == "Child"

        hist, earlier = cold.history(child)
        assert earlier == 0
        assert any(r.entry.get("text") == "First task." for r in hist)

        looked = cold.services["subagents"].look(parent, child)
        assert looked["title"] == "Child"
        assert looked["ended"] is True and looked["outcome"] == "failed"

        tree = cold.services["subagents"].tree(parent)
        child_entry = next(item for item in tree if item["id"] == child)
        assert child_entry["title"] == "Child" and child_entry["outcome"] == "failed"
        assert child_entry["use"].seconds == pytest.approx(9.0)

        sub_use, sub_incomplete = cold.services["subagents"].subtree_use_report(child)
        assert sub_use.seconds == pytest.approx(9.0) and not sub_incomplete
        cutoff_use, cutoff_missing, cutoff_damaged = log_use_report(
            child_path,
            until="2026-10-27T12:00:05+00:00",
        )
        assert cutoff_use.seconds == pytest.approx(9.0)
        assert not cutoff_missing and not cutoff_damaged

        assert cold.context_meter(child) is None
        assert isinstance(cold.logged_switches(child), dict)

        verified = cold.read_verified_records(child)
        assert verified[-1].entry.id == "original-child-terminal"
        assert verified[-1].entry.get("terminal_notice")["title"] == "Child"

        # Server session/read and initial session/watch replay succeed without touching disk.
        assert all(origin == child for _, origin in cold.record_sessions(child, hist))
        server = Server(cold, paths)
        read_reply = server.answer({"message": "session/read", "session": child})
        assert read_reply["ok"], read_reply
        assert any(
            (rec.get("entry", {}).get("fields") or {}).get("text") == "First task."
            for rec in read_reply["records"]
        )
        assert any(
            rec.get("entry", {}).get("id") == "original-child-terminal"
            for rec in read_reply["records"]
        )

        srv_sock, cli_sock = socket.socketpair()
        watch_thread = threading.Thread(
            target=server.watch,
            args=(srv_sock, {"message": "session/watch", "session": child}),
        )
        watch_thread.start()
        watch_events = []
        try:
            cli_sock.settimeout(5)
            reader_file = cli_sock.makefile("r", encoding="utf-8")
            try:
                for raw_line in reader_file:
                    event = json.loads(raw_line)
                    watch_events.append(event)
                    if (event.get("record") or {}).get("entry", {}).get("id") == "original-child-terminal":
                        break
            finally:
                reader_file.close()
        finally:
            cli_sock.close()
            watch_thread.join(timeout=5)
            srv_sock.close()
        record_events = [ev for ev in watch_events if "record" in ev]
        assert any(
            (ev["record"].get("entry", {}).get("fields") or {}).get("text") == "First task."
            for ev in record_events
        )
        assert any(
            ev["record"].get("entry", {}).get("id") == "original-child-terminal"
            for ev in record_events
        )

        # Read-only readers never modify disk.
        assert child_path.read_bytes() == original_bytes

        # Damaged logs still raise DamagedLog on strict readers and report damaged usage.
        for reader in (
            lambda: cold.read_branch(damaged_sid),
            lambda: cold.history(damaged_sid),
            lambda: cold.context_meter(damaged_sid),
            lambda: cold.logged_switches(damaged_sid),
        ):
            with pytest.raises(DamagedLog):
                reader()
        damaged_verified = cold.read_verified_records(damaged_sid)
        assert len(damaged_verified) == 1 and entries.has(damaged_verified[0].entry, "header")
        _, _, dmg_live = log_use_report(
            paths.sessions / f"{damaged_sid}.jsonl",
        )
        _, _, dmg_cutoff = log_use_report(
            paths.sessions / f"{damaged_sid}.jsonl",
            until="2026-10-27T12:00:05+00:00",
        )
        assert dmg_live and dmg_cutoff
        assert damaged_log.path.read_bytes() == damaged_bytes

        # A torn tail preserves the verified nine seconds and marks the report incomplete.
        with child_path.open("ab") as stream:
            stream.write(b'{"seq":')
        torn_live_use, torn_live_missing, torn_live_damaged = log_use_report(
            child_path,
        )
        assert torn_live_use.seconds == pytest.approx(9.0)
        assert not torn_live_missing and torn_live_damaged
        torn_cut_use, torn_cut_missing, torn_cut_damaged = log_use_report(
            child_path,
            until="2026-10-27T12:00:05+00:00",
        )
        assert torn_cut_use.seconds == pytest.approx(9.0)
        assert not torn_cut_missing and torn_cut_damaged
        torn_sub_use, torn_sub_incomplete = cold.services["subagents"].subtree_use_report(child)
        assert torn_sub_use.seconds == pytest.approx(9.0) and torn_sub_incomplete
    finally:
        cold.stop()
        cold.states.clear()
        cold.store.close()


def test_two_turn_child_projects_each_distinct_terminal_once(
    make_runtime, paths, monkeypatch,
):
    runtime = make_runtime({
        "Parent": ScriptedModel([{"content": "Parent ready."}]),
        "Two Turn Child": ScriptedModel([]),
    })
    runtime.services["mcp_servers"].door = None
    try:
        parent = send(runtime, "Parent", msg_id="p1")["session"]
        run_until_idle(runtime)
        with monkeypatch.context() as paused:
            paused.setattr(runtime, "wake", lambda *_: None)
            child, problem = runtime.services["subagents"].start(
                parent, runtime.live[parent], "Turn 1.", "fresh", "Two Turn Child", 1,
            )
        assert problem is None
        t1_row = runtime.store.next_queued(child)
        runtime.store.begin(t1_row["arrival"], child)
        runtime.store.admit("task-2", child, "user", "session", {"text": "Turn 2."})
        t2_row = [r for r in runtime.store.rows(child) if r["id"] == "task-2"][0]
        runtime.store.begin(t2_row["arrival"], child)

        def make_notice():
            return {
                "action": "send", "title": "Two Turn Child",
                "use": {
                    "seconds": 0.0, "weighted_tokens": 0,
                    "prompt_tokens": 0, "cached_tokens": 0, "completion_tokens": 0, "dollars": 0.0,
                },
                "incomplete": False,
            }

        lines = [
            {
                "seq": 1,
                "entry": {
                    "type": "chat/user_message", "id": "record-1", "origin": "user",
                    "created_at": "2026-10-27T12:00:00+00:00",
                    "fields": {"inbox": t1_row["id"], "source": "session", "text": "Turn 1."},
                },
            },
            {
                "seq": 2,
                "entry": {
                    "type": "sessions/turn_end", "id": "term-1", "origin": "system",
                    "created_at": "2026-10-27T12:00:01+00:00",
                    "fields": {
                        "inbox": t1_row["id"], "outcome": "failed", "detail": "first err",
                        "seconds": 0.0, "agent_seconds": 0.0, "wait_seconds": 0.0,
                        "terminal_notice": make_notice(),
                    },
                },
            },
            {
                "seq": 3,
                "entry": {
                    "type": "chat/user_message", "id": "record-2", "origin": "user",
                    "created_at": "2026-10-27T12:00:02+00:00",
                    "fields": {"inbox": "task-2", "source": "session", "text": "Turn 2."},
                },
            },
            {
                "seq": 4,
                "entry": {
                    "type": "sessions/turn_end", "id": "term-2", "origin": "system",
                    "created_at": "2026-10-27T12:00:03+00:00",
                    "fields": {
                        "inbox": "task-2", "outcome": "failed", "detail": "second err",
                        "seconds": 0.0, "agent_seconds": 0.0, "wait_seconds": 0.0,
                        "terminal_notice": make_notice(),
                    },
                },
            },
        ]
        write_child_log(runtime, child, lines)
    finally:
        runtime.stop()
        runtime.states.clear()
        runtime.store.close()

    cold = make_runtime({"Parent": ScriptedModel([]), "Two Turn Child": ScriptedModel([])})
    cold.services["mcp_servers"].door = None
    try:
        with monkeypatch.context() as paused:
            paused.setattr(cold, "dispatch", lambda *_: None)
            cold.start()
        notice_rows = [
            row for row in cold.store.rows(parent)
            if row["id"].startswith(f"subagent:{child}:")
        ]
        assert [row["id"] for row in notice_rows] == [
            f"subagent:{child}:term-1",
            f"subagent:{child}:term-2",
        ]
        assert "first err" in json.loads(notice_rows[0]["payload"])["text"]
        assert "second err" in json.loads(notice_rows[1]["payload"])["text"]
    finally:
        cold.stop()
        cold.store.close()


def test_project_log_repairs_refuses_duplicate_terminal_id_before_mutating_disk_or_db(
    make_runtime, paths, monkeypatch,
):
    runtime = make_runtime({
        "Parent": ScriptedModel([{"content": "Parent ready."}]),
        "Dup Terminal": ScriptedModel([]),
    })
    runtime.services["mcp_servers"].door = None
    try:
        parent = send(runtime, "Parent", msg_id="p1")["session"]
        run_until_idle(runtime)
        with monkeypatch.context() as paused:
            paused.setattr(runtime, "wake", lambda *_: None)
            child, problem = runtime.services["subagents"].start(
                parent, runtime.live[parent], "Turn 1.", "fresh", "Dup Terminal", 1,
            )
        assert problem is None
        t1_row = runtime.store.next_queued(child)
        runtime.store.begin(t1_row["arrival"], child)
        runtime.store.admit("task-2", child, "user", "session", {"text": "Turn 2."})

        dup_records = (
            build_record(1, "session", None, recorded_at="2026-10-27T12:00:00+00:00",
                         fields={"model": "scripted", "mode": "workspace"}, entry_id="hdr"),
            build_record(2, "user", None, recorded_at="2026-10-27T12:00:00+00:00",
                         fields={"inbox": t1_row["id"], "source": "session", "text": "Turn 1."},
                         entry_id="u1"),
            build_record(3, "turn_end", None, recorded_at="2026-10-27T12:00:01+00:00",
                         fields={"inbox": t1_row["id"], "outcome": "failed", "detail": "err1"},
                         entry_id="same"),
            build_record(4, "user", None, recorded_at="2026-10-27T12:00:02+00:00",
                         fields={"inbox": "task-2", "source": "session", "text": "Turn 2."},
                         entry_id="u2"),
            build_record(5, "turn_end", None, recorded_at="2026-10-27T12:00:03+00:00",
                         fields={"inbox": "task-2", "outcome": "failed", "detail": "err2"},
                         entry_id="same"),
        )
        raw_bytes = b"".join(map(encode_record, dup_records))
        child_path = runtime.log(child).path
        child_path.write_bytes(raw_bytes)
        lock = runtime.session_lock(child)
        lock.acquire()
        try:
            log = runtime.log(child, lock)
            with pytest.raises(ValueError, match="duplicate terminal record id"):
                runtime.turn_runner.project_log_repairs(
                    log, dup_records, inboxes={(t1_row["owner_key"], t1_row["id"]), ("", "task-2")},
                )
        finally:
            lock.release()
        assert child_path.read_bytes() == raw_bytes
        assert runtime.store.query("SELECT id FROM turn_receipts WHERE session = ?", child) == []
        assert [r for r in runtime.store.rows(parent) if r["id"].startswith(f"subagent:{child}:")] == []
    finally:
        runtime.stop()
        runtime.states.clear()
        runtime.store.close()


def test_resuming_begun_turn_with_restored_header_initializes_system_prompt_and_settings(
    make_runtime, paths, monkeypatch,
):
    child_model = ScriptedModel([{"content": "Resumed turn 2 answer."}])
    seed = make_runtime({
        "Parent": ScriptedModel([{"content": "Parent ready."}]),
        "Resume Child": ScriptedModel([]),
    })
    seed.services["mcp_servers"].door = None
    try:
        parent = send(seed, "Parent", msg_id="p1")["session"]
        run_until_idle(seed)
        with monkeypatch.context() as paused:
            paused.setattr(seed, "wake", lambda *_: None)
            child, problem = seed.services["subagents"].start(
                parent, seed.live[parent], "Turn 1.", "fresh", "Resume Child", 1,
            )
        assert problem is None
        t1_row = seed.store.next_queued(child)
        seed.store.begin(t1_row["arrival"], child)
        seed.store.admit("turn-2", child, "user", "session", {"text": "Resume me."})
        t2_row = [r for r in seed.store.rows(child) if r["id"] == "turn-2"][0]
        seed.store.begin(t2_row["arrival"], child)

        lines = [
            {
                "seq": 1,
                "entry": {
                    "type": "chat/user_message", "id": "u-t1", "origin": "user",
                    "created_at": "2026-10-27T12:00:00+00:00",
                    "fields": {"inbox": t1_row["id"], "source": "session", "text": "Turn 1."},
                },
            },
            {
                "seq": 2,
                "entry": {
                    "type": "sessions/turn_end", "id": "t1-end", "origin": "system",
                    "created_at": "2026-10-27T12:00:01+00:00",
                    "fields": {
                        "inbox": t1_row["id"], "outcome": "failed", "detail": "first failed",
                        "seconds": 0.0, "agent_seconds": 0.0, "wait_seconds": 0.0,
                        "terminal_notice": {
                            "action": "send", "title": "Resume Child",
                            "use": {
                                "seconds": 0.0, "weighted_tokens": 0,
                                "prompt_tokens": 0, "cached_tokens": 0, "completion_tokens": 0, "dollars": 0.0,
                            },
                            "incomplete": False,
                        },
                    },
                },
            },
            {
                "seq": 3,
                "entry": {
                    "type": "chat/user_message", "id": "u-t2", "origin": "user",
                    "created_at": "2026-10-27T12:00:02+00:00",
                    "fields": {"inbox": "turn-2", "source": "session", "text": "Resume me."},
                },
            },
        ]
        write_child_log(seed, child, lines, needs_model_settings=True)
    finally:
        seed.stop()
        seed.states.clear()
        seed.store.close()

    cold = make_runtime({"Parent": ScriptedModel([]), "Resume Child": child_model})
    cold.services["mcp_servers"].door = None
    try:
        with monkeypatch.context() as paused:
            paused.setattr(cold, "dispatch", lambda *_: None)
            cold.start()
        # Boot queues turn 2 for resume with the restored header's settings marker.
        cold.run_turn(child, cold.store.next_queued(child))
        assert len(child_model.calls) == 1, cold.read_branch(child)[-1].entry.get("error")
        first_request = child_model.calls[0]
        system_msgs = [m for m in first_request if m.get("role") == "system"]
        assert system_msgs and str(system_msgs[0].get("content") or "").strip()
        harness = cold.live[child]
        assert {"price", "reference_price", "billing"} <= harness.settings.keys()
        branch = cold.read_branch(child)
        ends = [r for r in branch if entries.has(r.entry, "turn_end")]
        assert len(ends) == 2 and ends[0].entry.id == "t1-end"
        assert any(r.entry.id == "u-t2" for r in branch)
        assert ends[1].entry.get("answer") == "Resumed turn 2 answer."
        # Multi-day offline downtime before resume must be excluded from turn 2's agent_seconds and usage.
        assert (ends[1].entry.get("agent_seconds") or 0.0) < 60.0
        assert ends[1].entry.get("terminal_notice")["use"]["seconds"] < 60.0
        sub_use, _ = cold.services["subagents"].subtree_use_report(child)
        assert sub_use.seconds < 60.0
    finally:
        cold.stop()
        cold.states.clear()
        cold.store.close()


def test_duplicate_terminal_id_blocks_session_on_boot_without_mutating_log_or_db(
    make_runtime, paths, monkeypatch,
):
    from dataclasses import replace
    seed = make_runtime({
        "Parent": ScriptedModel([{"content": "Parent ready."}]),
        "Dup Boot Child": ScriptedModel([]),
    })
    seed.services["mcp_servers"].door = None
    try:
        parent = send(seed, "Parent", msg_id="p1")["session"]
        run_until_idle(seed)
        with monkeypatch.context() as paused:
            paused.setattr(seed, "wake", lambda *_: None)
            child, problem = seed.services["subagents"].start(
                parent, seed.live[parent], "Turn 1.", "fresh", "Dup Boot Child", 1,
            )
        assert problem is None
        t1_row = seed.store.next_queued(child)
        seed.store.begin(t1_row["arrival"], child)
        seed.store.admit("task-2", child, "user", "session", {"text": "Turn 2."})
        t2_row = [r for r in seed.store.rows(child) if r["id"] == "task-2"][0]
        seed.store.begin(t2_row["arrival"], child)

        child_path = paths.sessions / f"{child}.jsonl"
        records = (
            replace(
                build_record(
                    1, "session", None, recorded_at="2026-10-27T12:00:00+00:00",
                    fields={"model": "scripted", "mode": "workspace"},
                    entry_id="hdr",
                ),
                log_format=timeline.LOG_FORMAT,
            ),
            build_record(
                2, "user", None, recorded_at="2026-10-27T12:00:00+00:00",
                fields={"inbox": t1_row["id"], "source": "session", "text": "Turn 1."},
                entry_id="u1",
            ),
            build_record(
                3, "turn_end", None, recorded_at="2026-10-27T12:00:01+00:00",
                fields={"inbox": t1_row["id"], "outcome": "failed", "detail": "err1"},
                entry_id="same",
            ),
            build_record(
                4, "user", None, recorded_at="2026-10-27T12:00:02+00:00",
                fields={"inbox": "task-2", "source": "session", "text": "Turn 2."},
                entry_id="u2",
            ),
            build_record(
                5, "turn_end", None, recorded_at="2026-10-27T12:00:03+00:00",
                fields={"inbox": "task-2", "outcome": "failed", "detail": "err2"},
                entry_id="same",
            ),
        )
        raw_bytes = b"".join(encode_record(r) for r in records)
        child_path.write_bytes(raw_bytes)
    finally:
        seed.stop()
        seed.states.clear()
        seed.store.close()

    cold = make_runtime({"Parent": ScriptedModel([]), "Dup Boot Child": ScriptedModel([])})
    cold.services["mcp_servers"].door = None
    try:
        cold.start()
        assert cold.state(child).blocked is True
        assert child_path.read_bytes() == raw_bytes
        statuses = {r["id"]: r["status"] for r in cold.store.rows(child)}
        assert statuses[t1_row["id"]] == "delivered"
        assert statuses["task-2"] == "delivered"
        assert cold.store.query("SELECT id FROM turn_receipts WHERE session = ?", child) == []
        assert [r for r in cold.store.rows(parent) if r["id"].startswith(f"subagent:{child}:")] == []
    finally:
        cold.stop()
        cold.states.clear()
        cold.store.close()


@pytest.mark.parametrize("answer_fields, saved_reply, expected", [
    ({}, "The saved answer.", "\nThe saved answer."),
    ({"answer": ""}, "The saved answer.", "finished with an empty reply"),
    ({}, None, None),
])
def test_answered_notice_uses_the_answer_from_its_own_turn(make_runtime, monkeypatch,
                                                        answer_fields, saved_reply, expected):
    runtime = make_runtime({"Parent": ScriptedModel([{"content": "Ready."}])})
    runtime.services["mcp_servers"].door = None
    parent = send(runtime, "Parent", msg_id="parent")["session"]
    run_until_idle(runtime)
    with monkeypatch.context() as paused:
        paused.setattr(runtime, "wake", lambda *_: None)
        service = runtime.services["subagents"]
        child, error = service.start(parent, runtime.live[parent], "Do work.", "fresh", "Child", 1)
        assert error is None
        task = runtime.store.next_queued(child)
        runtime.store.begin(task["arrival"], child)
        log = runtime.log(child)
        log.append("session", model="scripted", mode="workspace")
        log.append("user", text="Earlier task.", inbox="earlier")
        log.append("assistant", entries=(entries.make("text", fields={"text": "An earlier answer."}),))
        log.append("turn_end", inbox="earlier", outcome="answered", answer="An earlier answer.",
                   terminal_notice={"action": "suppress"})
        log.append("user", text="Do work.", inbox=task["id"], source="session")
        if saved_reply is not None:
            log.append("assistant", entries=(entries.make("text", fields={"text": saved_reply}),))
        end = log.append("turn_end", inbox=task["id"], outcome="answered", **answer_fields,
                         terminal_notice={"action": "send", "title": "Child", "use": vars(Use()), "incomplete": False})
        runtime.store.update_session(child, title="Renamed child")
        runtime.rebuild_ahead()
    notices = runtime.store.query("SELECT payload FROM inbox WHERE id = ?", f"subagent:{child}:{end.entry.id}")
    if expected is None:
        assert notices == []
    else:
        [notice] = notices
        text = json.loads(notice["payload"])["text"]
        assert "Child" in text and "Renamed child" not in text and expected in text
    looked = service.look(parent, child)
    assert looked["title"] == "Renamed child"
    assert looked["answer"] == answer_fields.get("answer", saved_reply)
    rendered = subagents("read", id=child, session_subagents=runtime.live[parent].tool_context["session_subagents"])
    assert "Renamed child" in rendered
    if looked["answer"]:
        assert "Its last turn's answer:\nThe saved answer." in rendered
    else:
        assert "Its last turn ended with no answer." in rendered


def test_boot_queues_the_healthy_child_notice_without_rebuilding_its_blocked_parent(
    make_runtime, monkeypatch,
):
    from dataclasses import replace

    runtime = make_runtime({"Parent": ScriptedModel([{"content": "Ready."}])})
    runtime.services["mcp_servers"].door = None
    parent = send(runtime, "Parent", msg_id="parent")["session"]
    run_until_idle(runtime)
    with monkeypatch.context() as paused:
        paused.setattr(runtime, "wake", lambda *_: None)
        child, error = runtime.services["subagents"].start(
            parent, runtime.live[parent], "Do work.", "fresh", "Child", 1,
        )
        assert error is None
        task = runtime.store.next_queued(child)
        runtime.store.begin(task["arrival"], child)
        child_log = runtime.log(child)
        child_log.append("session", model="scripted", mode="workspace")
        child_log.append("user", text="Do work.", inbox=task["id"], source="session")
        child_end = child_log.append("turn_end", inbox=task["id"], outcome="answered", answer="Child answered.")

        parent_log = runtime.log(parent)
        parent_end = parent_log.records()[-1]
        duplicate = build_record(
            parent_end.seq + 1,
            replace(parent_end.entry, fields={**parent_end.entry.fields, "inbox": "duplicate"}),
        )
        with parent_log.path.open("ab") as stream:
            stream.write(encode_record(duplicate))
        parent_log.invalidate()
        runtime.state(parent).clear_harness()
        parent_bytes = parent_log.path.read_bytes()
        parent_row = runtime.store.session(parent)
        runtime.rebuild_ahead()
        runtime.rebuild_ahead()

    assert runtime.state(parent).blocked and not runtime.state(child).blocked
    assert runtime.store.session(parent) == parent_row
    assert parent_log.path.read_bytes() == parent_bytes
    assert runtime.store.session(child)["log_seq"] == child_end.seq
    notices = [row for row in runtime.store.rows(parent) if row["id"].startswith(f"subagent:{child}:")]
    assert [(row["id"], row["status"]) for row in notices] == [(f"subagent:{child}:{child_end.entry.id}", "queued")]
