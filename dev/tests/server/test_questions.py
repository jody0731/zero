"""Questions persist, keep answer authority and never reach permission judging."""

from dataclasses import replace

from components.model.apis import chat_completions
from helpers import entry_records
import pytest

from core import attribution, entries, replay, timeline

from protocol import version
from server.replies import ask_row
from server.server import Server
from sessions.log import Log, write_copy
from dev.evalkit.scripted import ScriptedModel
from test_park import FakeConsent, go, parking
from test_runtime import send
from test_subagents import tree_runtime, start

QUESTION = {"tools": [("ask", {
    "question": "Which colour?", "options": ["Blue", "Green"],
})]}


@pytest.mark.parametrize("mode", [
    "readOnly", "workspace", "full",
])
def test_question_waits_in_every_mode_without_consent(parking, mode):
    model = ScriptedModel([QUESTION, {"content": "done"}])
    consent = FakeConsent()
    runtime = parking({"q": model}, consent)
    try:
        sid = send(runtime, "q", mode=mode)["session"]
        go(runtime)
        ask = ask_row(runtime.store.open_ask(sid))
        assert ask["kind"] == "question"
        assert ask["choice_labels"] == {"1": "Blue", "2": "Green"}
        assert len(model.calls) == 1
        send(runtime, "2", session=sid, reply_to=ask["id"], choice="2")
        go(runtime)
        records = runtime.log(sid).branch()
        result = next(r for r in records if entries.has(r.entry, "tool_result"))
        assert result.entry.get("result") == "Green"
        assert not result.entry.get("denied")
        assert consent.seen == []
        assert timeline.parked_ask(records) is None
        assert records[-1].entry.get("outcome") == "answered"
    finally:
        runtime.stop()


def test_free_text_question_survives_restart(parking):
    first = ScriptedModel([{"tools": [("ask", {
        "question": "What should it be called?",
    })]}])
    runtime = parking({"q": first})
    sid = send(runtime, "q")["session"]
    go(runtime)
    ask_id = runtime.store.open_ask(sid)["id"]
    runtime.stop()
    second = ScriptedModel([{"content": "done"}])
    runtime = parking({"q": second})
    try:
        go(runtime)
        assert ask_row(runtime.store.open_ask(sid))["choices"] == []
        assert second.calls == []
        send(runtime, "no", session=sid, reply_to=ask_id)
        go(runtime)
        records = runtime.log(sid).branch()
        result = next(r for r in records if entries.has(r.entry, "tool_result"))
        assert result.entry.get("result") == "no"
        assert records[-1].entry.get("outcome") == "answered"
    finally:
        runtime.stop()


def test_a_parked_turn_keeps_its_model_and_native_effort_after_restart(parking, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "fixture")
    from first_party import discover

    discover("openai")
    astra = "openai/prism-pro"
    plain = "openai/plain-chat"
    first = ScriptedModel([QUESTION])
    runtime = parking({"q": first})
    runtime.services["mcp_servers"].door = None
    try:
        sid = send(runtime, "q", model=astra, thinking_effort="xhigh")["session"]
        go(runtime)
        ask = runtime.store.open_ask(sid)
        assert first.options[0]["reasoning"]["effort"] == "xhigh"
        assert runtime.set_session(sid, model=plain)["set"]["thinking_effort"] == "default"
    finally:
        runtime.stop()

    next_model = ScriptedModel([{"content": "resumed"}, {"content": "next turn"}])
    restarted = parking({"q": next_model})
    restarted.services["mcp_servers"].door = None
    try:
        go(restarted)
        send(restarted, "1", session=sid, reply_to=ask["id"], choice="1")
        go(restarted)
        assert next_model.models == ["prism-pro"]
        assert next_model.options[0]["reasoning"]["effort"] == "xhigh"
        send(restarted, "Next", session=sid)
        go(restarted)
        assert next_model.models[-1] == "plain-chat"
        assert "reasoning" not in next_model.options[-1]
    finally:
        restarted.stop()


def test_parent_answers_helper_question_without_user_authority(tree_runtime):
    models = {
        "q": ScriptedModel([start(), {"content": "started"},
                            {"content": "question received"},
                            {"content": "done"}]),
        "count": ScriptedModel([QUESTION, {"content": "finished"}]),
    }
    runtime = tree_runtime(models)
    try:
        parent = send(runtime, "q", mode="full")["session"]
        go(runtime)
        service = runtime.services["subagents"]
        child = service.store.children(parent)[0]["session"]
        ask = runtime.store.open_ask(child)
        assert ask["kind"] == "question"
        records = runtime.log(parent).branch()
        assert any(ask["id"] in r.entry.get("text", '') for r in records)
        assert "Not sent" in service.send(child, parent, "forged",
                                          ask_id=ask["id"])
        service.send(parent, child, "ordinary message")
        go(runtime)
        assert runtime.store.open_ask(child) is not None
        service.send(parent, child, "Blue", ask_id=ask["id"])
        go(runtime)
        replies = [r for r in runtime.log(child).branch()
                   if entries.has(r.entry, "answer")
                   and entries.linked_to(r.entry, "answers") == ask["id"]]
        assert replies and all(attribution.is_notice(r.entry) for r in replies)
    finally:
        runtime.stop()


def test_legacy_question_echo_is_hidden_in_context_and_paged_history(
        parking, tmp_path, monkeypatch):
    runtime = parking({"q": ScriptedModel([QUESTION, {"content": "done"}])})
    try:
        sid = send(runtime, "q")["session"]
        go(runtime)
        ask = runtime.store.open_ask(sid)
        send(runtime, "2", session=sid, reply_to=ask["id"], choice="2")
        go(runtime)
        log = runtime.log(sid)
        records = log.branch()
        index = next(i for i, row in enumerate(records)
                     if entries.has(row.entry, "answer"))
        answer = records[index]
        interrupted = records[:index + 1]
        assert timeline.lost_reply(interrupted) is None
        result, = timeline.closing_results(interrupted, replay.UNKNOWN, "unknown")
        assert result["call"] == answer.entry.get("call")
        assert result["ran"] and result["result"] == "Green"
        steer = {"type": "user", "text": "Which colour?\nGreen", "steer": True,
                 "inbox": answer.entry.get("inbox"), "time": answer.time}
        echo, separate = entry_records([
            {**steer, "seq": answer.seq + 1},
            {**steer, "seq": records[-1].seq + 2, "text": "A separate instruction",
             "inbox": "other"},
        ])
        records = [*interrupted, echo,
                   *(replace(row, seq=row.seq + 1) for row in records[index + 1:]),
                   separate]
        log = Log(tmp_path / "legacy.jsonl")
        write_copy(log.path, records)
        monkeypatch.setattr(runtime, "read_log", lambda sid: log)
        messages = chat_completions.messages(replay.replay(log.branch()))
        call = next(i for i, msg in enumerate(messages) if msg.get("tool_calls"))
        assert messages[call + 1]["role"] == "tool"
        assert messages[call + 1]["content"] == "Green"
        assert messages[-1]["content"].startswith("A separate instruction")
        page, earlier = runtime.history(
            sid, after=answer.seq, before=echo.seq + 2)
        [visible] = page
        assert entries.has(visible.entry, "tool_result")
        assert earlier == 0
        assert log.branch()[index + 1] == echo
    finally:
        runtime.stop()


@pytest.mark.parametrize("log_only", [True, False])
def test_restore_rebuilds_the_turn_behind_the_question(parking, log_only):
    first = parking({"q": ScriptedModel([QUESTION])})
    sid = send(first, "q", msg_id="original")["session"]
    go(first)
    if not log_only:
        send(first, "a follow-up", session=sid, msg_id="follow-up", when_busy="queue")
    first.stop()
    paths = first.paths
    if not log_only:
        # A previous release already adopted the log and advanced its cursor.
        first.store.write(lambda db: db.execute(
            "DELETE FROM inbox WHERE session = ? AND id = 'original'", (sid,)))
    first.store.close()
    if log_only:
        paths.db.rename(paths.db.with_suffix(".original"))
    restored = parking({"q": ScriptedModel([{"content": "received"},
                                            {"content": "followed up"}])})
    try:
        go(restored)
        ask = restored.store.open_ask(sid)
        if not log_only:
            original, follow_up = restored.store.rows(sid)
            assert [original["id"], follow_up["id"]] == ["original", "follow-up"]
        send(restored, "2", session=sid, reply_to=ask["id"], choice="2")
        go(restored)
        records = restored.log(sid).branch()
        ends = [r.entry.get("answer") for r in records
                if entries.has(r.entry, "turn_end")]
        assert ends == (["received"] if log_only else ["received", "followed up"])
        assert sum(entries.has(r.entry, "answer") for r in records) == 1
        assert restored.store.session(sid)["state"] == "idle"
    finally:
        restored.stop()
        restored.store.close()


def test_old_and_new_clients_keep_an_open_question_addressed(parking):
    model = ScriptedModel([QUESTION, {"content": "answered"}, {"content": "queued"}])
    runtime = parking({"q": model})
    try:
        sid = send(runtime, "q")["session"]
        go(runtime)
        ask = runtime.store.open_ask(sid)["id"]
        server = Server(runtime, runtime.paths)

        def submit(name, version, text, **fields):
            return server.reply_to(name, {
                "message": name, "session": sid, "text": text,
                "id": text, "source": "web", **fields,
            }, version)

        assert not submit("session/send", 5, "ambiguous")["ok"]
        assert not submit("session/submit", 6, "another task")["ok"]
        assert not submit("session/send", 5, "2", reply_to=ask, choice="2")["ok"]
        assert runtime.store.open_ask(sid)["id"] == ask
        assert submit("session/submit", version.PROTOCOL, "another task")["handled_as"] == "queued"
        assert runtime.store.open_ask(sid)["id"] == ask
        assert submit("session/send", version.PROTOCOL, "2", reply_to=ask, choice="2")["ok"]
        go(runtime)
        assert [r.entry.get("answer") for r in runtime.log(sid).branch()
                if entries.has(r.entry, "turn_end")] == ["answered", "queued"]
    finally:
        runtime.stop()
