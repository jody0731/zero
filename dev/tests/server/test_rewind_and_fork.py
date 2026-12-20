"""The conversation's tree through the server: the user's messages to
begin from, a rewind to before one (its note from the log, the settings
carried, refused while anything runs), a fork into a new session (its
records copied as they are, so its first call starts as the parent's did),
and a notice whose sender started on a part a rewind left behind."""

from operating_system.linux import sandbox as linux
import json
import subprocess
import time

import pytest

from components.context.results import folder_of
from components.sandbox import sandbox
from components.usage.spend import LogUse, Use
from core import entries, timeline
from sessions.entries import to_line
from helpers import turn_running, unsent

from server import runtime as rt
from server.runtime import Refused
from sessions.log import Log
from dev.evalkit.scripted import ScriptedModel


def send(runtime, text, session=None, **fields):
    fields.setdefault("source", "cli")
    return runtime.admit(rt.Message(f"id-{time.monotonic_ns()}", text, session,
                                    **fields))


def run_until_idle(runtime):
    if not runtime.started:
        runtime.start()
    assert runtime.wait(timeout=10), "the runtime didn't go idle"


def records(paths, sid):
    return Log(paths.sessions / f"{sid}.jsonl").records()


def two_turns(make_runtime, script=()):
    """A session of two turns, "q" and "again"; its model, kept to go on."""
    model = ScriptedModel([{"content": "one"}, {"content": "two"}, *script])
    runtime = make_runtime({"q": model})
    sid = send(runtime, "q")["session"]
    run_until_idle(runtime)
    send(runtime, "again", session=sid)
    run_until_idle(runtime)
    return runtime, model, sid


def test_the_users_messages_are_listed_newest_first(make_runtime):
    runtime, _, sid = two_turns(make_runtime)
    listed = runtime.rewind_points(sid)
    assert [m["text"] for m in listed] == ["again", "q"]
    with pytest.raises(Refused, match="no session"):
        runtime.rewind_points("nope")


def test_a_rewind_leaves_what_came_after_and_the_next_turn_goes_on_from_there(
    make_runtime, paths,
):
    runtime, model, sid = two_turns(make_runtime, [{"content": "three"}])
    again = runtime.rewind_points(sid)[0]
    reply = runtime.rewind(sid, again["seq"])
    assert reply["text"] == "again"
    rewind = reply["rewind"]
    log = records(paths, sid)
    before = [r for r in log if r.seq < again["seq"]]
    assert rewind.parent == before[-1].seq
    assert rewind.entry.get("left_from") == again["seq"]
    assert "again" not in entries.text(rewind.entry)
    # Nothing was removed: the log only grew
    assert [r.seq for r in log] == list(range(1, len(log) + 1))
    send(runtime, "something else", session=sid)
    run_until_idle(runtime)
    call = unsent(model.calls[-1])
    contents = [m.get("content") for m in call]
    assert contents[1:4] == ["q", "one", entries.text(rewind.entry)]
    assert "again" not in contents and "two" not in contents
    assert contents[-1] == "something else"
    # Listed again: the branch's own messages only
    assert [m["text"] for m in runtime.rewind_points(sid)] == ["something else",
                                                               "q"]


def test_a_rewind_waits_for_a_running_turn_and_needs_a_users_message(
    make_runtime,
):
    runtime, _, sid = two_turns(make_runtime)
    with turn_running(runtime, sid):
        with pytest.raises(Refused, match="once it ends"):
            runtime.rewind(sid, 2)
    with pytest.raises(Refused, match="isn't one of the user's messages"):
        runtime.rewind(sid, 1)
    with pytest.raises(Refused, match="isn't on the conversation's current branch"):
        runtime.rewind(sid, 999)


def test_a_session_whose_harness_cant_be_built_still_rewinds(
    make_runtime, paths, monkeypatch,
):
    runtime, _, sid = two_turns(make_runtime)
    again = runtime.rewind_points(sid)[0]

    def gone(*args, **kwargs):
        raise RuntimeError("its model server is gone")

    # A rewind calls no model: it goes on with no hooks and their lines
    monkeypatch.setattr(runtime, "harness", gone)
    reply = runtime.rewind(sid, again["seq"])
    assert "again" not in entries.text(reply["rewind"].entry)
    assert records(paths, sid)[-1] == reply["rewind"]
    assert [m["text"] for m in runtime.rewind_points(sid)] == ["q"]


def test_what_the_part_left_behind_changed_goes_on_as_a_switch(
    make_runtime, paths,
):
    runtime, model, sid = two_turns(make_runtime, [{"content": "three"},
                                                   {"content": "four"}])
    again = runtime.rewind_points(sid)[0]
    # A switch the user made after "again": on the part a rewind leaves
    runtime.set_session(sid, mode="readOnly")
    send(runtime, "third", session=sid)
    run_until_idle(runtime)
    assert any(timeline.is_switch(r) for r in records(paths, sid))
    runtime.rewind(sid, again["seq"])
    # The branch has no switch now; the session still runs in readOnly
    assert json.loads(runtime.store.session(sid)["switch"]) == {"mode": "readOnly"}
    send(runtime, "go on", session=sid)
    run_until_idle(runtime)
    branch = Log(paths.sessions / f"{sid}.jsonl").branch()
    switches = [r for r in branch if timeline.is_switch(r)]
    assert switches and switches[-1].entry.get("to") == {"mode": "readOnly"}
    assert timeline.running_with(branch)["mode"] == "readOnly"


def test_a_fork_copies_the_branch_and_its_first_call_starts_as_the_parents(
    make_runtime, paths,
):
    runtime, model, sid = two_turns(make_runtime, [{"content": "forked"}])
    parent_call = model.calls[-1]
    again = runtime.rewind_points(sid)[0]
    reply = runtime.fork(sid, again["seq"])
    assert reply["text"] == "again"
    new = reply["session"]
    assert new["parent"] == sid and new["title"] == "q"
    assert new["workspace"] == runtime.store.session(sid)["workspace"]
    copied = records(paths, new["id"])
    original = records(paths, sid)
    head = copied[0].entry.get("forked_from")
    assert head["session"] == sid and head["ancestors"] == (sid,)
    assert head["seq"] == again["seq"] - 1
    # Every record as it was, numbers kept, the header naming the parent
    assert tuple(copied[1:]) == tuple(r for r in original if 1 < r.seq < again["seq"])
    # Its own row in its header, in place of the parent's
    assert {k: v for k, v in copied[0].entry.fields.items()
            if k not in ("forked_from", "row")} == {
        k: v for k, v in original[0].entry.fields.items() if k != "row"}
    assert copied[0].entry.entries == original[0].entry.entries
    fork_point = entries.linked_to(copied[0].entry, "forked_from")
    assert fork_point == copied[-1].entry.id
    assert copied[0].entry.get("row")["parent"] == sid
    send(runtime, "a fresh go", session=new["id"])
    run_until_idle(runtime)
    call = model.calls[-1]
    # The system message byte for byte, then the same conversation: cached
    assert call[:3] == parent_call[:3]
    assert unsent(call[3]["content"]) == "a fresh go"
    note = call[4]["content"]
    assert note.startswith(f"<notice from=\"fork\">\nYou are in a fork of session {sid},")
    assert "Earlier jobs and subagents report to the parent session" in note
    assert "Later work in the parent" in note
    assert "again" not in note
    assert "again" not in json.dumps(call[1:])
    # The parent goes on untouched
    assert records(paths, sid) == original


def test_fork_before_first_request_does_not_send_the_parent_title(make_runtime):
    runtime, model, sid = two_turns(make_runtime, [{"content": "New result."}])
    first = runtime.rewind_points(sid)[-1]
    reply = runtime.fork(sid, first["seq"])
    send(runtime, "Fresh request", session=reply["session"]["id"])
    run_until_idle(runtime)
    assert all(m.get("content") != first["text"] for m in model.calls[-1])
    note = model.calls[-1][-1]["content"]
    assert f'("{first["text"]}")' not in note


@pytest.fixture
def fork_with_results(make_runtime, paths):
    model = ScriptedModel([{"content": "Parent"}, {"content": "Child"}])
    runtime = make_runtime({"q": model})
    sid = send(runtime, "q", mode="workspace")["session"]
    run_until_idle(runtime)
    child = runtime.fork(sid)["session"]["id"]
    send(runtime, "following up", session=child)
    run_until_idle(runtime)
    folders = [folder_of(paths.sessions / f"{session}.jsonl") for session in (sid, child)]
    for folder, content in zip(folders, ("parent", "child")):
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "sample").write_text(content)
    try:
        yield runtime.harness(child).tool_context, folders
    finally:
        runtime.stop(timeout=5)


def test_fork_shares_results_read_only_until_outside_approval(fork_with_results):
    context, folders = fork_with_results
    inside = linux.command(context["sandbox"].prepare(["true"]))
    outside = linux.command(context["outside"].prepare(["true"]))
    for folder in folders:
        index = inside.index(str(folder))
        assert inside[index - 1:index + 2] == ["--ro-bind-try", str(folder), str(folder)]
        assert str(folder) not in outside
    assert "--tmpfs" not in outside


def test_fork_approval_restores_host_writes_to_both_results(fork_with_results):
    context, folders = fork_with_results
    for name, expect_write in (("sandbox", False), ("outside", True)):
        box = context[name]
        check = "" if expect_write else "! "
        args = linux.command(box.prepare([
            "/bin/sh", "-c", f'cat "$1" "$2" && {check}echo edited > "$1" && {check}echo edited > "$2"',
            "read", *(str(folder / "sample") for folder in folders),
        ]))
        result = subprocess.run(args, env=box.env(), capture_output=True, text=True, timeout=5)
        assert result.returncode == 0, result.stderr
        assert result.stdout == "parentchild"
        for folder, original in zip(folders, ("parent", "child")):
            assert (folder / "sample").read_text() == ("edited\n" if expect_write else original)


def test_a_fork_of_a_fork_gets_its_own_note(make_runtime, paths):
    runtime, model, sid = two_turns(make_runtime, [{"content": "a"},
                                                   {"content": "b"}])
    first = runtime.fork(sid)["session"]["id"]
    send(runtime, "in the first fork", session=first)
    run_until_idle(runtime)
    second = runtime.fork(first)["session"]["id"]
    send(runtime, "in the second fork", session=second)
    run_until_idle(runtime)
    notes = [r for r in records(paths, second) if r.entry.get("kind") == "forked"]
    assert [n.entry.get("text").split(" (")[0] for n in notes] == [
        f"<notice from=\"fork\">\nYou are in a fork of session {sid}",
        f"<notice from=\"fork\">\nYou are in a fork of session {first}",
    ]
    head = records(paths, second)[0].entry.get("forked_from")
    assert head["ancestors"] == (first, sid)
    # A fork of all of it: its parent hadn't gone on past it
    assert "had gone on past here" not in notes[-1].entry.get("text")


def test_a_fork_of_all_of_it_waits_for_the_last_turn_to_end(make_runtime, paths):
    runtime, _, sid = two_turns(make_runtime)
    reply = runtime.fork(sid)
    assert reply["text"] == ""
    assert records(paths, reply["session"]["id"])[1:] == records(paths, sid)[1:]
    with turn_running(runtime, sid):
        with pytest.raises(Refused, match="its last turn hasn't ended"):
            runtime.fork(sid)


def test_a_notice_whose_sender_started_on_a_part_left_behind_says_so(
    make_runtime, paths,
):
    runtime, model, sid = two_turns(make_runtime, [{"content": "noted"}])
    again = runtime.rewind_points(sid)[0]
    started_from = again["seq"] + 1
    runtime.rewind(sid, again["seq"])
    runtime.store.write(lambda db: runtime.store.queue_notice(
        db, "job:j-1:end", sid, "job",
        {"text": "Job j-1 ended.", "job": "j-1", "started_from_seq": started_from}))
    runtime.dispatch()
    run_until_idle(runtime)
    [notice] = [r for r in records(paths, sid) if r.entry.get("source") == "job"]
    assert notice.entry.get("left_behind") is True
    assert notice.entry.get("started_from_seq") == started_from
    text = unsent(model.calls[-1][-1]["content"])
    assert text == ('<notice from="job">\n[This started from record '
                    f"{started_from} of this session's log, on a part of the "
                    "conversation a rewind left behind.]\nJob j-1 ended.\n"
                    "</notice>")


@pytest.mark.parametrize("legacy", [False, True])
def test_deleting_middle_fork_keeps_inherited_search_limits(make_runtime, legacy):
    runtime, _, root = two_turns(make_runtime, [{"content": "latermarker"}])
    middle = runtime.fork(root)["session"]["id"]
    child = runtime.fork(middle)["session"]["id"]
    if legacy:
        log = runtime.log(child)
        records = list(log.records())
        line = to_line(records[0])
        del line["entry"]["fields"]["forked_from"]["ancestor_cutoffs"]
        records[0] = timeline.read_record(line)
        log.path.write_text("".join(json.dumps(to_line(r)) + "\n" for r in records))
    send(runtime, "after fork", session=root)
    run_until_idle(runtime)
    runtime.delete(middle)
    find = runtime.services["session_search"].find
    options = dict(asking=child, session=root, recover_discarded=False)
    assert find(query="latermarker", **options)["record_count"] == 0
    assert find(query="again", **options)["record_count"] == 1
    nearby = find(around=999, **options)["records"]
    assert all("latermarker" not in r["text"] for r in nearby)
    grandchild = runtime.fork(child)["session"]["id"]
    assert find(asking=grandchild, session=root, query="again",
                recover_discarded=False)["record_count"] == 1


@pytest.mark.parametrize("nested", [False, True])
def test_search_keeps_fork_limits_after_header_loss(make_runtime, paths, nested):
    config = paths.home / "models.toml"
    config.write_text(config.read_text() + "price = [1, 2, 4]\n")

    def offline_runtime(models):
        runtime = make_runtime(models)
        runtime.services["mcp_servers"].door = None
        return runtime

    first, _, root = two_turns(offline_runtime, [{"content": "postforkmarker"}])
    middle = first.fork(root)["session"]["id"]
    child = first.fork(middle)["session"]["id"] if nested else middle
    parent = middle if nested else root
    saved = json.loads(first.store.session(child)["forked_from"])
    assert saved["ancestor_cutoffs"][root] == first.read_records(root)[-1].seq
    send(first, "New parent work.", session=root)
    run_until_idle(first)
    path = first.log(child).path
    contents = b"unreadable fork header\n" + path.read_bytes().split(b"\n", 1)[1]
    first.stop()
    first.store.close()

    if nested:
        migrated = offline_runtime({})
        try:
            run_until_idle(migrated)
            assert json.loads(migrated.store.session(child)["forked_from"]) == saved
        finally:
            migrated.stop()
            migrated.store.close()

    next_model = ScriptedModel([{"content": "childafterrepair", "prompt_tokens": 100, "completion_tokens": 20}])
    again = offline_runtime({"q": next_model})
    path.write_bytes(contents)
    try:
        run_until_idle(again)
        assert next_model.calls == []
        header = again.read_header(child)
        assert header.seq == 1 and timeline.matches_repair_header(header, child)
        fork = header.entry.get("forked_from")
        assert entries.thaw(fork) == {**saved, "seq": 0}
        assert again.store.session(child)["parent"] == parent
        assert json.loads(again.store.session(child)["forked_from"]) == saved
        assert path.read_bytes().startswith(contents)
        find = again.services["session_search"].find
        target = {"asking": child, "session": root}
        ordinary = {**target, "recover_discarded": False}
        assert find(query="postforkmarker", **ordinary)["record_count"] == 0
        assert find(query="again", **ordinary)["record_count"] == 1
        assert all("postforkmarker" not in row["text"] for row in find(around=999, **ordinary)["records"])
        assert find(query="postforkmarker", **target)["record_count"] == 0
        assert all("postforkmarker" not in row["text"] for row in find(around=999, **target)["records"])
        assert find(query="postforkmarker", session=root, asking=None)["record_count"] == 1
        assert any("postforkmarker" in row["text"] for row in find(around=999, session=root)["records"])
        send(again, "Child follow-up.", session=child)
        run_until_idle(again)
        assert len(next_model.calls) == 1, again.read_branch(child)[-1].entry.fields
        hit, = find(asking=child, session=child, query="childafterrepair", recover_discarded=False)["records"]
        assert hit["seq"] <= saved["seq"]
        branch = again.read_branch(child)
        recorded = timeline.settings_now(branch)
        original_reader = Use()
        for record in branch:
            if record.seq > fork["seq"] and entries.has(record.entry, "assistant_reply"):
                original_reader.add_call(record, recorded)
        live_reader = LogUse(path).read()
        for use in (original_reader, live_reader):
            assert (use.prompt_tokens, use.completion_tokens, use.weighted_tokens) == (100, 20, 180)
            assert use.dollars == pytest.approx(0.00028)
        newer = again.fork(child)["session"]["id"]
        assert find(asking=newer, session=root, query="again", recover_discarded=False)["record_count"] == 1
        assert find(asking=newer, session=root, query="postforkmarker", recover_discarded=False)["record_count"] == 0
        opening, = again.rewind_points(newer)
        narrowed = again.fork(newer, opening["seq"])["session"]["id"]
        assert find(asking=narrowed, session=root, query="again", recover_discarded=False)["record_count"] == 1
        assert find(asking=narrowed, session=root, query="postforkmarker", recover_discarded=False)["record_count"] == 0
    finally:
        again.stop()
        again.store.close()


def test_empty_idle_fork_recovers_its_ancestry_before_it_can_be_forked_again(make_runtime):
    seed = make_runtime({})
    root = send(seed, "Before fork marker.")["session"]
    try:
        row = seed.store.next_queued(root)
        log = seed.log(root)
        log.append("session", model="scripted", mode="workspace")
        log.append("user", inbox=row["id"], source="cli", text="Before fork marker.")
        for _ in range(6):
            log.append("note", text="An observation.")
        end = log.append("turn_end", inbox=row["id"], outcome="answered", answer="Saved.")
        seed.store.finish(row["arrival"], root, "idle", end.seq)
        child = seed.fork(root)["session"]["id"]
        saved = json.loads(seed.store.session(child)["forked_from"])
        assert saved["seq"] == saved["ancestor_cutoffs"][root] == 9
        assert seed.store.session(child)["log_seq"] == 0
        log.append("user", source="cli", text="After fork marker.")
        seed.log(child).path.write_bytes(b"")
    finally:
        seed.stop()
        seed.store.close()

    for _ in range(2):
        boot = make_runtime({})
        boot.services["mcp_servers"].door = None
        try:
            run_until_idle(boot)
            [header] = boot.read_records(child)
            assert header.log_format == timeline.LOG_FORMAT and timeline.matches_repair_header(header, child)
            assert entries.thaw(header.entry.get("forked_from")) == {**saved, "seq": 0}
            assert boot.store.session(child)["state"] == "idle"
            assert json.loads(boot.store.session(child)["forked_from"]) == saved
            grandchild = boot.fork(child)["session"]["id"]
            find = boot.services["session_search"].find
            for asking in (child, grandchild):
                ordinary = {"asking": asking, "session": root, "recover_discarded": False}
                assert find(query="Before", **ordinary)["record_count"] == 1
                assert find(query="After", **ordinary)["record_count"] == 0
                around = find(around=99, **ordinary)["records"]
                assert [record["text"] for record in around] == ["Before fork marker."]
        finally:
            boot.stop()
            boot.store.close()
