"""Portability, trust, and replay across the conversation's real boundaries."""

import json
from dataclasses import replace
from pathlib import Path
from types import MappingProxyType

import pytest

from components.context.room import entry_tokens
from core import entries, replay as replay_log, timeline
from core.control import Control
from core.llm import Draft, Reply, check_tool_results
from core.records import Step
from dev.home_copy_check import model_reading
from helpers import assistant_entry, entry_records
from dev.tests.model.fake_server import FakeServer
from components.model.apis import (
    APIS, chat_completions, conversation as model_conversation,
)
from components.model.apis import responses
from server import replies
from server.admission import Message
from server.main import build_runtime
from server.store import Store
from components.session_search.index import searchable
from sessions.log import Log, write_copy

GOLDEN = Path(__file__).with_name("golden_entries")
TIME = "2026-11-21T09:00:00-05:00"


class MemoryKeyring:
    value = None

    def get(self):
        return self.value

    def set(self, value):
        self.value = value


def fixture_entries(name):
    raw = json.loads((GOLDEN / f"{name}.json").read_text())
    found = tuple(entries.Entry.from_dict(node) for node in raw)
    assert [node.to_dict() for node in found] == raw
    return found


@pytest.mark.parametrize("name", ["interleaved", "unknown"])
def test_json_timeline_round_trips_through_the_log(tmp_path, name):
    found = fixture_entries(name)
    log = Log(tmp_path / "golden.jsonl")
    for node in found:
        log.append(node)
    lines = [json.loads(line) for line in log.path.read_text().splitlines()]
    assert lines[0] == {"seq": 1, "entry": found[0].to_dict(),
                        "type": "session", "format": timeline.LOG_FORMAT}
    assert lines[1:] == [{"seq": seq, "entry": node.to_dict()}
                         for seq, node in enumerate(found[1:], 2)]
    assert tuple(record.entry for record in log.records()) == found


def test_narrower_origins_and_times_inherit_at_every_depth():
    report, attachment = fixture_entries("unknown")
    assert [(origin, created_at, depth) for _, origin, created_at, depth
            in entries.walk(report)] == [
        ("system", report.created_at, 0), ("system", report.created_at, 1),
        ("tool", report.created_at, 1),
    ]
    assert [origin for _, origin, _, _ in entries.walk(attachment)] == ["user", "tool"]


@pytest.mark.parametrize(("parent", "child"), [
    ("system", "user"), ("user", "system"), ("model", "user"), ("tool", "user"),
    ("model", "system"), ("tool", "model"),
])
def test_trust_cannot_escalate_past_an_inheriting_parent(parent, child):
    raw = {"type": "future/outer", "id": "outer", "origin": parent, "created_at": TIME,
           "entries": [{"type": "future/inner", "entries": [
               {"type": "future/leaf", "origin": child},
           ]}]}
    with pytest.raises(entries.EntryError):
        entries.Entry.from_dict(raw)
    leaf = entries.Entry("future/leaf", origin=child)
    inner = entries.Entry("future/inner", entries=(leaf,))
    with pytest.raises(entries.EntryError):
        entries.Entry("future/outer", origin=parent, entries=(inner,))


def test_fields_are_immutable_data():
    report, _ = fixture_entries("unknown")
    assert isinstance(report.fields, MappingProxyType)
    assert isinstance(report.get("unfamiliar"), tuple)
    assert isinstance(report.get("unfamiliar")[-1], MappingProxyType)
    with pytest.raises(TypeError):
        report.get("unfamiliar")[-1]["type"] = "fake/changed"


def test_unknown_envelope_keys_round_trip_and_remain_out_of_app_fields(tmp_path):
    raw = fixture_entries("unknown")[0].to_dict()
    raw["future_envelope"] = {"conditional": [None, {"name": "opaque"}]}
    raw["entries"][0]["future_nullable"] = None
    root = entries.Entry.from_dict(raw)
    log = Log(tmp_path / "future.jsonl")
    log.append(root)
    saved = Log(log.path).records()[0].entry
    assert saved.to_dict() == raw
    assert "opaque" not in json.dumps(entries.public(saved))


def test_ordinary_parent_field_cannot_change_the_operational_branch(tmp_path):
    log = Log(tmp_path / "parent.jsonl")
    header = log.append("session", system_prompt="Help.")
    log.append("user", text="First message", source="cli")
    entry = entries.root("user_message", "user", text="Still on the branch", parent=1)
    appended = log.append(entry)
    read_back = Log(log.path).branch()
    assert [record.seq for record in read_back] == [1, 2, 3]
    assert appended.parent is None and read_back[-1].parent is None
    assert read_back[-1].entry.get("parent") == 1
    log.append("rewind", parent=header.seq, text="Rewound")
    assert [record.seq for record in Log(log.path).branch()] == [1, 4]


def test_unknown_execution_condition_never_reaches_the_tool(scripted, monkeypatch):
    session, _ = scripted([])
    draft = Draft()
    draft.calls[0] = {"id": "call", "name": "job", "arguments": "{}",
                      "condition": {"after": "review"}}
    draft.finish_reason = "tool_calls"
    monkeypatch.setattr(session.model, "call", lambda *a, **kw: Reply(draft))
    with pytest.raises(entries.UnsupportedCondition, match="tools/call"):
        session.run_turn("Inspect the inventory")
    assert all(
        not entries.has(record.entry, "tool_result") for record in session.log.records()
    )
    future = entries.Entry("future/action", origin="model")
    with pytest.raises(entries.EntryError, match="unsupported executable entry type"):
        entries.ensure_executable(future)


@pytest.mark.parametrize(("changes", "error"), [
    ({"extra": {"future_condition": True}}, "condition"),
    ({"links": (entries.Link("after", "other"),)}, "condition"),
    ({"entries": (entries.Entry("future/value"),)}, "children"),
    ({"fields": {"name": "read_file"}}, "invalid executable fields"),
    ({"fields": {"name": "read_file", "arguments": {}}}, "invalid executable fields"),
    ({"origin": "tool"}, "model call IDs"),
    ({"origin": "user"}, "cannot contain"),
])
def test_executable_calls_must_be_whole_understood_model_leaves(changes, error):
    batch = fixture_entries("interleaved")[2]
    entries.ensure_executable(batch)
    with pytest.raises(entries.EntryError, match=error):
        call = replace(batch.entries[2], **changes)
        entries.ensure_executable(replace(batch, entries=(call,)))


def test_unknown_reply_children_and_duplicate_call_ids_fail_as_a_batch():
    batch = fixture_entries("interleaved")[2]
    future = entries.Entry("future/action")
    with pytest.raises(entries.EntryError, match="unsupported executable entry type"):
        entries.ensure_executable(replace(batch, entries=(*batch.entries, future)))
    duplicate = replace(batch.entries[2], id="separate-id")
    with pytest.raises(entries.EntryError, match="distinct nonempty model call IDs"):
        entries.ensure_executable(replace(batch, entries=(*batch.entries, duplicate)))


def test_hosted_output_child_guard_and_execution_state_validation():
    text_child = entries.make("text", fields={"text": "caption"})
    hosted = entries.make(
        "hosted_output",
        fields={"kind": "image_generation_call", "execution": "server",
                "status": "completed"},
        entries=(text_child,),
    )
    reply = entries.make("assistant_reply", origin="model", entries=(hosted,))
    entries.ensure_executable(reply)

    # A hosted output cannot smuggle an executable tool_call child.
    smuggled_call = entries.make(
        "tool_call", id="call_smuggled",
        fields={"name": "run_command", "arguments": "{}"},
    )
    bad_child = replace(hosted, entries=(smuggled_call,))
    with pytest.raises(entries.UnsupportedCondition, match="cannot contain executable"):
        entries.ensure_executable(replace(reply, entries=(bad_child,)))

    # A hosted output with client execution or non-completed status fails closed.
    bad_exec = entries.make(
        "hosted_output",
        fields={"kind": "tool_search_call", "execution": "client",
                "status": "completed"},
    )
    with pytest.raises(entries.UnsupportedCondition, match="hosted output state"):
        entries.ensure_executable(replace(reply, entries=(bad_exec,)))

    bad_status = entries.make(
        "hosted_output",
        fields={"kind": "web_search_call", "execution": "server",
                "status": "in_progress"},
    )
    with pytest.raises(entries.UnsupportedCondition, match="hosted output state"):
        entries.ensure_executable(replace(reply, entries=(bad_status,)))

    # Unknown entry types raise UnsupportedCondition (a subclass of EntryError).
    unrecognized = entries.Entry(
        "model/unrecognized_output",
        fields={"type": "mcp_approval_request"},
    )
    with pytest.raises(entries.UnsupportedCondition, match="mcp_approval_request"):
        entries.ensure_executable(replace(reply, entries=(unrecognized,)))

    # Hosted-only replies are non-empty in Step.read_reply and replay.model_entry.
    draft = Draft()
    draft.hosted_outputs[0] = {
        "kind": "image_generation_call", "execution": "server",
        "status": "completed",
    }
    draft.finish_reason = "stop"
    step = Step(None, 1)
    step.reply = Reply(draft, route="r")
    step.read_reply()
    assert step.empty is False
    saved = entries.make(
        "assistant_reply", id="r-hosted", origin="model", created_at=TIME,
        fields={"empty": True}, entries=(hosted,),
    )
    assert replay_log.model_entry(timeline.LogRecord(seq=2, entry=saved)) is saved


def assert_chat_roles(messages):
    """A strict template permits one leading system directive and a user first."""
    first = 1 if messages[0]["role"] == "system" else 0
    if messages[first]["role"] != "user":
        raise ValueError("the first turn must be from the user")
    if any(message["role"] == "system" for message in messages[first:]):
        raise ValueError("system instructions must appear first")


def test_chat_starts_with_a_user_when_retained_history_starts_with_assistant():
    system, *_, assistant = fixture_entries("interleaved")
    with pytest.raises(ValueError, match="first turn"):
        assert_chat_roles([{"role": "system"}, {"role": "assistant"}])
    kept = chat_completions.request("test", (system, assistant))["messages"]
    assert_chat_roles(kept)
    assert kept[1] == {"role": "user", "content": ""}
    assert kept[2]["content"] == entries.project(assistant)


@pytest.mark.parametrize("api", [chat_completions, responses])
def test_wire_batches_keep_timeline_origin_links_and_relative_order(tmp_path, api):
    conversation = fixture_entries("interleaved")
    log = Log(tmp_path / "interleaved.jsonl")
    for node in conversation:
        log.append(node)
    replay = replay_log.replay(log.records())
    assert replay == conversation
    check_tool_results(replay)
    assert [node.origin for node in replay[2:8]] == [
        "model", "tool", "user", "system", "system", "tool",
    ]
    assert [entries.linked_to(replay[i], "answers") for i in (3, 7)] == [
        "read-inventory", "second",
    ]
    assert entries.linked_to(replay[5], "forked_from") == "batch"
    wire = api.request("test", replay, route="different")
    if api is responses:
        parts = wire["input"]
        calls = [p["call_id"] for p in parts if p["type"] == "function_call"]
        results = [p["call_id"] for p in parts if p["type"] == "function_call_output"]
    else:
        parts = wire["messages"]
        assert_chat_roles(parts)
        call_message = next(p for p in parts if p.get("tool_calls"))
        calls = [p["id"] for p in call_message["tool_calls"]]
        results = [p["tool_call_id"] for p in parts if p["role"] == "tool"]
    assert calls == results == ["first", "second"]
    first, second, steer, fork, handoff = (
        next(i for i, part in enumerate(parts)
             if text in (part.get("content") or part.get("output") or ""))
        for text in ("Inventory lists", "Manifest lists", "damaged crates separately",
                     "branch continues", "manifest is still needed")
    )
    assert first + 1 == second < steer < fork < handoff
    assert parts[fork]["role"] == ("system" if api is responses else "user")
    if api is responses:
        assert [part["type"] for part in parts[first - 2:first]] == ["function_call", "function_call"]
    else:
        assert parts[first - 1] is call_message
    assert parts[steer]["role"] == parts[handoff]["role"] == "user"
    assert parts[-1]["role"] == "assistant"
    assert "opaque" not in json.dumps(wire)
    assert "opaque" in json.dumps(api.request("test", replay, route="original"))
    assert [node.to_dict() for node in replay] == [
        node.to_dict() for node in fixture_entries("interleaved")
    ]


def test_unknown_entry_projection_keeps_evidence_out_of_system_authority():
    conversation = fixture_entries("unknown")
    for api, key in ((chat_completions, "messages"), (responses, "input")):
        wire = api.request("model", conversation)[key]
        assert wire[0]["role"] == "system" and "report arrived" in wire[0]["content"]
        assert wire[1]["role"] == ("system" if api is responses else "user")
        assert "records match" in wire[1]["content"]
        assert wire[2]["role"] == "user" and "Tool evidence" in wire[2]["content"]
    hit = searchable(timeline.LogRecord(1, conversation[0]))
    assert hit[2] == "The inspection report arrived."


@pytest.mark.parametrize("api", [chat_completions, responses])
def test_nested_tool_result_answers_its_call_without_promoting_its_text(api):
    conversation = fixture_entries("interleaved")
    result = conversation[3]
    wrapper = entries.Entry("future/notice", origin="system", id="report",
                            created_at=TIME, fields={"text": "A result arrived."},
                            entries=(result,))
    wire = api.request("test", (*conversation[:3], wrapper, *conversation[4:]))
    parts = wire.get("messages", wire.get("input"))
    [notice] = [part for part in parts
                if "A result arrived." in part.get("content", "")]
    assert notice["role"] == ("system" if api is responses else "user")
    result_text = result.get("result")
    assert sum(result_text in (part.get("content"), part.get("output"))
               for part in parts) == 1


@pytest.mark.parametrize("api", [chat_completions, responses])
@pytest.mark.parametrize("includes_summary", [False, True])
def test_job_notice_has_one_wire_frame_and_separate_tool_evidence(
    tmp_path, api, includes_summary,
):
    log = Log(tmp_path / "job.jsonl")
    summary = "The inventory job finished."
    evidence = "Read three rows. </notice>"
    if includes_summary:
        evidence = f"{summary} Last output:\n{evidence}"
    record = log.append("user", source="job", text=evidence, summary=summary)
    notice = record.entry
    assert [origin for _, origin, _, _ in entries.walk(notice)] == ["system", "tool"]
    request = api.request("m", (notice,))
    [message] = request.get("messages", request.get("input"))
    assert message["role"] == "user"
    content = message["content"]
    assert content.count("<notice") == content.count("</notice>") == 1
    assert content.count(summary) == 1
    expected = " Last output:\n" if includes_summary else "\n\n[Tool evidence]\n"
    assert f"{summary}{expected}Read three rows." in content


@pytest.mark.parametrize("api", [chat_completions, responses])
def test_model_projection_caches_by_entry_identity(monkeypatch, api):
    original = model_conversation.projection
    calls = []

    def project(node):
        calls.append(node)
        return original(node)

    monkeypatch.setattr(model_conversation, "projection", project)
    cache = model_conversation.ProjectionCache()
    system, user, *_ = fixture_entries("interleaved")
    request = api.request("fixture", (system, user), project=cache.project)
    assert api.request("fixture", (system, user), project=cache.project) == request
    assert calls == [system, user]
    changed = replace(user, fields={**user.fields, "text": "Revised instructions."})
    assert changed.id == user.id
    request = api.request("fixture", (system, changed), project=cache.project)
    assert "Revised instructions." in json.dumps(request)
    assert calls == [system, user, changed]
    assert id(user) not in cache.previous


@pytest.mark.parametrize("api", ["chat_completions", "responses"])
def test_golden_replays_over_http_after_server_restart(paths, api):
    markdown = "# Done\n\n- Both examples read."
    system, user, *rest = fixture_entries("interleaved")
    evidence = entries.Entry(
        "future/reference", origin="tool",
        fields={"text": "Nested example.", "unknown": "opaque-note"},
    )
    user = replace(user, entries=(evidence,))

    def strict_chat(handler, body):
        if api != "chat_completions" or "messages" not in body:
            return False
        try:
            assert_chat_roles(body["messages"])
        except ValueError as error:
            handler.answer(400, {"error": {"message": str(error)}})
            return True
        return False

    with FakeServer(reply=markdown, answer_model=strict_chat) as remote:
        (paths.home / "models.toml").write_text(
            f'[fixture]\nurl = "{remote.url}"\napi = "{api}"\ncontext_window = 65536\n',
        )
        initial = build_runtime(paths, model="fixture/small")
        try:
            initial.store.admit("initial", "golden", "user", "cli", {"text": "Read"},
                                new_session={"title": "Golden", "source": "cli",
                                             "model": "fixture/small",
                                             "mode": "workspace", "network": "on"})
            log = initial.log("golden")
            header = initial.harness("golden").session_record()
            log.append("session", **{**header, "system_prompt": entries.text(system)})
            for node in (user, *rest):
                log.append(node)
            log.append("turn_end", inbox="initial", outcome="answered",
                       answer="Three crates, one damaged.")
            [previous] = initial.store.rows("golden")
            initial.store.finish(previous["arrival"], "golden", "idle")
            original = log.path.read_bytes()
        finally:
            initial.stop()
            initial.store.close()

        restarted = build_runtime(paths, model="fixture/small")
        try:
            restarted.start()
            assert restarted.admit(Message(
                "new", "Check again", session="golden", source="cli",
            ))["admitted"]
            assert restarted.wait(timeout=8)
            log = restarted.log("golden")
            found = log.branch()
            assert found[-1].entry.get("answer") == markdown, found[-1]
            assert log.path.read_bytes().startswith(original)
            replay = replay_log.replay(found)
            ids = [node.id for node in replay]
            assert ids.index("inventory-returned") < ids.index("steer")
            assert ids.index("steer") < ids.index("manifest-returned")
            assert found[1].entry.to_dict() == user.to_dict()
            assert [entries.linked_to(node, "answers") for node in replay
                    if entries.has(node, "tool_result")] == ["read-inventory", "second"]
            [body] = [body for _, _, body in remote.seen if body and body.get("stream")]
            wire = body.get("input", body.get("messages"))
            text = json.dumps(wire)
            assert "Nested example." in text
            assert "manifest is still needed" in text and "branch continues" in text
            assert "opaque" not in text
            first, steer, second = [text.index(value) for value in (
                "Inventory lists", "damaged crates separately", "Manifest lists",
            )]
            assert first < second < steer
            output_positions = [i for i, item in enumerate(wire)
                                if item.get("type") == "function_call_output" or item.get("role") == "tool"]
            assert output_positions == [output_positions[0], output_positions[0] + 1]
            if api == "responses":
                results = [item["call_id"] for item in wire
                           if item["type"] == "function_call_output"]
            else:
                results = [item["tool_call_id"] for item in wire
                           if item["role"] == "tool"]
            assert results == ["first", "second"]
        finally:
            restarted.stop()
            restarted.store.close()


def test_protocol_entries_keep_internal_fields_out_of_reads_and_watches(tmp_path):
    log = Log(tmp_path / "public.jsonl")
    log.append("session", system_prompt="hidden system prompt", mode="workspace",
               settings={"out_of_view": "hidden setting"})
    log.append("step", step=1, hook_errors=[{"error": "hidden hook"}])
    log.append("assistant", step=1, fallback_price=[1, 2, 3],
               entry=entries.make("assistant_reply", origin="model", entries=(
                   entries.make("text", fields={"text": "Visible answer"}),
               )))
    log.append("tool", call="x", tool="read_file", result="Declined", ran=False,
               denied=True, undeclared="private sentinel")
    plugin = log.append("future/plugin", undeclared="private sentinel")
    ask = log.append("ask", ask="question", tool="read_file", command="Visible question",
                     notes={"private": "hidden notes"})
    public = replies.records(log.records())
    data = json.dumps(public)
    for hidden in ("hidden", "out_of_view", "hook_errors", "fallback_price", "notes",
                   "private sentinel"):
        assert hidden not in data
    assert "Visible answer" in data and "Visible question" in data
    assert public[0]["entry"]["fields"]["mode"] == "workspace"
    assert public[-1]["entry"]["fields"]["command"] == "Visible question"
    assert "denied" not in public[-3]
    assert public[-3]["entry"]["fields"]["denied"] is True
    assert replies.event({"record": plugin})["record"] == public[-2]
    watched = replies.event({"record": ask})
    assert watched == {"record": public[-1]}
    assert "hidden notes" not in json.dumps(watched)
    draft = {"draft": {"step": 1, "text": "# Started", "reasoning": 0, "calls": []}}
    assert replies.event(draft) == draft


def test_tokenizer_and_apps_have_independent_views():
    conversation = fixture_entries("interleaved")
    batch = conversation[2]
    measured = []
    entry_tokens(batch, lambda text: measured.append(text) or 1)
    assert "opaque" not in "".join(measured)
    app = replies.record(timeline.LogRecord(3, batch))
    assert "opaque" not in json.dumps(app)
    assert [child["type"] for child in app["entry"]["entries"]] == [
        "chat/reasoning", "chat/text", "tools/call", "tools/call",
    ]


@pytest.mark.parametrize("api", [chat_completions, responses])
def test_format_11_preserves_folds_and_resumes_with_markdown(
    tmp_path, scripted, api,
):
    session, model = scripted([{"raw_content": ["**", "Checked**\n"]}])
    session.model.api = api
    header = session.session_record()
    old_reply = {"answer": "Two matches.", "why": "Both receipts have the same date.",
                 "next": {"user": "Choose a copy.", "zero": "Archive it."}}
    reply_text = "Two matches.\n\nBoth receipts have the same date.\n\nChoose a copy.\n\nArchive it."
    state = {"route": "original", "items": [{"type": "reasoning", "id": "rs_1",
                                             "summary": [], "encrypted_content": "x"}],
             "future": {"list": [{"opaque": "legacy marker"}, None]}}
    past = [
        {"type": "session", **header},
        {"type": "user", "text": "Check the receipts", "inbox": "first"},
        {"type": "assistant", "step": 1, "finish_reason": "stop", "prompt_tokens": 0,
         "entry": assistant_entry({"content": reply_text, "provider_state": state}),
         "reply": old_reply},
        {"type": "turn_end", "outcome": "answered", "answer": "Two matches.",
         "reply": old_reply, "inbox": "first"},
        {"type": "user", "text": "Check the amount too", "inbox": "second"},
    ]
    log = Log(tmp_path / "state" / "sessions" / "saved.jsonl")
    log.path.parent.mkdir(parents=True)
    write_copy(log.path, entry_records(past))
    original = log.path.read_bytes()
    saved = log.records()
    assert log.path.read_bytes() == original
    assert replies.record(saved[2])["entry"]["fields"]["reply"] == old_reply
    assert replies.record(saved[3])["entry"]["fields"]["reply"] == old_reply
    active = [json.loads(line) for line in log.path.read_text().splitlines()]
    assert active[0]["type"] == "session" and active[0]["format"] == timeline.LOG_FORMAT
    assert all("seq" not in row["entry"].get("fields", {}) for row in active)
    [private] = entries.matching(log.records()[2].entry, "private_continuation")
    assert private.get("kind") == "response_item"
    assert entries.thaw(private.get("item")) == state["items"][0]
    original_route = responses.request("test", replay_log.replay(log.records()),
                                       route="original")
    # Stateless store=false replay strips server-minted top-level "id" on the wire
    # while keeping encrypted_content and summary intact (and "id" preserved on disk).
    expected_replay_item = {
        key: value for key, value in state["items"][0].items() if key != "id"
    }
    assert expected_replay_item in original_route["input"]
    assert "legacy marker" not in json.dumps(original_route)
    assert "legacy marker" not in json.dumps(replies.record(log.records()[2]))
    expected = [
        {"role": "system", "content": header["system_prompt"]},
        {
            "role": "user",
            "content": replay_log.sent(saved[1].entry),
        },
        {
            "role": "assistant",
            "content": reply_text,
        },
        {
            "role": "user",
            "content": replay_log.sent(saved[-1].entry),
        },
    ]
    assert model_reading(replay_log.replay(log.records())) == expected
    session.restore(log)
    drafts = []
    turn = session.resume(control=Control(draft=lambda _, draft: drafts.append(
        draft.content)))
    assert session.run(turn) == "answered"
    assert drafts[:2] == ["**", "**Checked**\n"]
    assert all(text == "**Checked**\n" for text in drafts[2:])
    shown = [item.get("content") for item in model.calls[0]]
    assert reply_text in shown
    assert "Your public reply" not in shown[0]
    assert log.records()[-1].entry.get("answer") == "**Checked**\n"
    assert "reply" not in replies.record(log.records()[-1])


def test_model_calls_read_saved_history_without_a_whole_history_sweep(
    scripted, tmp_path, monkeypatch,
):
    session, _ = scripted([])
    seen = []
    monkeypatch.setattr(session.model, "call", lambda timeline, *a, **kw: seen.append(
        timeline))
    turn = session.open_turn("Remember value-counting-91.")
    session.call_model(Step(turn, 1))
    assert seen[0] is session.entries
    assert "value-counting-91" in entries.project(seen[0][-1])
    assert "value-counting-91" in session.log.path.read_text()
    session.call_model(Step(turn, 2))
    assert seen[1] is seen[0]


def test_log_flushes_every_record_and_syncs_at_boundaries(tmp_path, monkeypatch):
    import os

    log = Log(tmp_path / "durable.jsonl")
    synced = []
    monkeypatch.setattr(os, "fsync", lambda fd: synced.append(fd))
    log.append("session", system_prompt="System", settings={})
    assert len(synced) == 2
    for role in ("assistant_reply", "step", "retry", "note", "switch", "system_prompt"):
        node = entries.root(role, "system", text="visible after flush")
        record = log.append(node)
        assert log.last_record() == record
    assert len(synced) == 2
    for role in ("user_message", "notice", "ask", "answer", "tool_result", "turn_end",
                 "compaction_handoff", "rewind"):
        fields = {"outcome": "answered"} if role == "turn_end" else {"text": role}
        record = log.append(entries.root(role, "system", **fields))
        assert log.last_record() == record
    assert len(synced) == 10


def test_store_writer_uses_wal_normal(tmp_path):
    store = Store(tmp_path / "state.sqlite")
    try:
        assert store.writer.db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert store.writer.db.execute("PRAGMA synchronous").fetchone()[0] == 1
    finally:
        store.close()


def test_entries_add_is_idempotent_for_identical_specs_and_rejects_conflicts():
    spec = entries.EntrySpec("test/idempotent_spec", frozenset(("note",)), role="test_idempotent_role")
    try:
        entries.add(spec)
        entries.add(spec)
        with pytest.raises(entries.EntryError, match="already declared"):
            entries.add(replace(spec, traits=frozenset(("other",))))
        with pytest.raises(entries.EntryError, match="already declared"):
            entries.add(entries.EntrySpec("test/conflicting_role", frozenset(), role=spec.role))
    finally:
        entries.SPECS.pop(spec.type, None)
        entries._ROLES.pop(spec.role, None)
