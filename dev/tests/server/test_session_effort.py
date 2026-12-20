"""Session thinking effort, route changes, and persisted settings."""

import json

import pytest

from core import entries, timeline

import assembly
from server import runtime as rt
from dev.evalkit.scripted import ScriptedModel
from test_runtime import log_of, send


def answer(text="done"):
    return {"content": text}


def turn(runtime, text, sid=None, **fields):
    """Send a message and wait for the turn to settle; the session's id."""
    sid = send(runtime, text, session=sid, **fields)["session"]
    if not runtime.started:
        runtime.start()
    assert runtime.wait(timeout=10), "the runtime didn't go idle"
    return sid


@pytest.fixture(autouse=True)
def workspace(tmp_path, monkeypatch, paths, no_real_web):
    from first_party import discover

    monkeypatch.setenv("OPENAI_API_KEY", "fixture")
    discover("openai")
    (tmp_path / "workspace").mkdir()


def scripted(turns):
    return ScriptedModel([answer() for _ in range(turns)])


def test_a_model_switch_writes_the_system_message_again_for_the_new_model(
    make_runtime, paths
):
    model = scripted(2)
    runtime = make_runtime({"hello": model})
    sid = turn(runtime, "hello")
    runtime.set_session(sid, model="other-model")
    turn(runtime, "again", sid)
    records = log_of(paths, sid)
    [rebuilt] = [r for r in records if entries.has(r.entry, "system_prompt")]
    assert rebuilt.entry.get("why") == "model"
    assert "running on other-model" in entries.text(rebuilt.entry)
    # Before the note, so the model reads its new name first, then what changed
    [switch] = [r for r in records if timeline.is_switch(r)]
    assert rebuilt.seq < switch.seq
    assert "running on other-model" in model.calls[-1][0]["content"]


def test_runs_with_says_what_the_next_turn_takes(make_runtime):
    runtime = make_runtime({"hello": scripted(1)})
    sid = turn(runtime, "hello")
    now = runtime.runs_with(sid)
    assert (now["mode"], now["network"], now["model"], now["thinking_effort"]) == (
        "workspace", "on", "scripted", "default",
    )
    runtime.set_session(sid, thinking_effort="low", mode="readOnly")
    now = runtime.runs_with(sid)
    assert (now["mode"], now["thinking_effort"]) == ("readOnly", "low")
    with pytest.raises(rt.Refused, match="no session"):
        runtime.runs_with("nope")


def test_a_new_sessions_effort_comes_with_its_first_message(make_runtime, paths):
    runtime = make_runtime({"hello": scripted(1)})
    sid = turn(runtime, "hello", thinking_effort="low")
    records = log_of(paths, sid)
    assert records[0].entry.get("settings")["thinking_effort"] == "low"
    # Made with it: no switch to note
    assert not any(timeline.is_switch(r) for r in records)
    with pytest.raises(rt.Refused, match="thinking_effort needs one thinking effort"):
        send(runtime, "hi", thinking_effort="two words")


def test_first_turn_publishes_effort_before_retiring_the_queue(make_runtime, monkeypatch, paths):
    """Include the read between consuming the switch and opening the turn."""
    runtime = make_runtime({"hello": scripted(1)})
    original = runtime.harness_for_turn
    reads = []

    def before_open(sid, *args, **kwargs):
        harness = original(sid, *args, **kwargs)
        reads.append((runtime.store.session(sid)["switch"],
                      runtime.runs_with(sid)["thinking_effort"]))
        return harness

    monkeypatch.setattr(runtime, "harness_for_turn", before_open)
    sid = turn(runtime, "hello", thinking_effort="low")
    assert reads == [(None, "low")]
    assert len([r for r in log_of(paths, sid) if r.entry.type == "sessions/header"]) == 1


def test_model_switch_revalidates_inherited_and_explicit_effort(
    make_runtime, paths,
):
    from server.server import Server

    astra = "openai/prism-pro"
    plain = "openai/plain-chat"
    model = scripted(4)
    runtime = make_runtime({"hello": model})
    sid = turn(runtime, "hello", model=astra, thinking_effort="xhigh")
    changed = runtime.set_session(sid, model=plain)
    assert changed["set"] == {
        "model": plain, "thinking_effort": "default",
    }
    assert len(changed["feedback"]) == 1
    assert runtime.runs_with(sid)["thinking_effort"] == "default"
    turn(runtime, "use the new model", sid)
    assert "reasoning" not in model.options[-1]
    assert reset_notes(paths, sid) == changed["feedback"]
    expected = f'<notice from="environment">\n{changed["feedback"][0]}\n</notice>'
    assert {"type": "message", "role": "user", "content": expected} in model.calls[-1]

    with pytest.raises(rt.Refused, match="Available efforts include default"):
        runtime.set_session(sid, thinking_effort="medium")
    assert runtime.runs_with(sid)["thinking_effort"] == "default"
    runtime.set_session(sid, model=astra, thinking_effort="medium")
    assert runtime.runs_with(sid)["thinking_effort"] == "medium"
    turn(runtime, "use the separately selected effort", sid)
    assert model.options[-1]["reasoning"]["effort"] == "medium"

    server = Server(runtime, paths)
    reply = server.answer({"message": "session/set", "session": sid, "thinking_effort": None})
    assert reply["set"] == {"thinking_effort": "default"}
    assert runtime.runs_with(sid)["thinking_effort"] == "default"
    turn(runtime, "use the route default", sid)
    assert "reasoning" not in model.options[-1]


def test_model_switch_resets_efforts_queued_for_the_previous_model(make_runtime, paths):
    astra, plain = "openai/prism-pro", "openai/plain-chat"
    model = scripted(2)
    runtime = make_runtime({"hello": model})
    sid = turn(runtime, "hello", model=astra)
    runtime.set_session(sid, thinking_effort="xhigh")
    switched = runtime.set_session(sid, model=plain)
    assert switched["set"] == {
        "model": plain, "thinking_effort": "default",
    }
    queued = json.loads(runtime.store.session(sid)["switch"])
    assert queued["thinking_effort"] == "default"
    assert runtime.runs_with(sid)["thinking_effort"] == "default"
    turn(runtime, "after both edits", sid)
    assert len(model.calls) == 2 and "reasoning" not in model.options[-1]
    assert reset_notes(paths, sid) == switched["feedback"]
    assert runtime.store.session(sid)["switch"] is None


def reset_notes(paths, sid):
    from server import replies

    notes = [replies.record(record) for record in log_of(paths, sid)
             if record.entry.get("kind") == "effort_selection"]
    assert all("audience" not in note for note in notes)
    blocks = [note["entry"]["fields"]["text"] for note in notes]
    for block in blocks:
        assert block.startswith('<notice from="environment">\n') and block.endswith("\n</notice>")
    return [block.split("\n", 1)[1].removesuffix("\n</notice>") for block in blocks]


def test_effort_reset_survives_another_model_switch_and_restart(make_runtime, paths):
    astra, plain, sol = "openai/prism-pro", "openai/plain-chat", "openai/prism"
    model = scripted(2)
    runtime = make_runtime({"hello": model})
    runtime.services["mcp_servers"].door = None
    sid = turn(runtime, "hello", model=astra, thinking_effort="xhigh")
    first = runtime.set_session(sid, model=plain)
    assert first["set"]["thinking_effort"] == "default"
    assert runtime.services["models"].effort_support(sol, "xhigh", tools=True) is True
    assert runtime.set_session(sid, model=sol)["set"] == {"model": sol}
    assert runtime.runs_with(sid)["thinking_effort"] == "default"
    runtime.stop()
    runtime.store.close()

    reopened = make_runtime({"hello": model})
    reopened.services["mcp_servers"].door = None
    assert reopened.runs_with(sid)["thinking_effort"] == "default"
    turn(reopened, "after reopening", sid)
    assert len(model.calls) == 2 and "reasoning" not in model.options[-1]
    assert reopened.runs_with(sid)["model"] == sol
    assert reopened.runs_with(sid)["thinking_effort"] == "default"
    assert reset_notes(paths, sid) == first["feedback"]
    reopened.stop()


def test_an_effort_reset_is_logged_once_if_consuming_the_switch_fails(
    make_runtime, paths, monkeypatch,
):
    model = scripted(2)
    runtime = make_runtime({"hello": model})
    sid = turn(runtime, "hello", model="openai/prism-pro", thinking_effort="xhigh")
    switched = runtime.set_session(sid, model="openai/plain-chat")
    update = runtime.store.update_session

    def interrupted(session, **fields):
        if session == sid and fields == {"switch": None}:
            raise OSError("The switch could not be cleared.")
        return update(session, **fields)

    with monkeypatch.context() as failure:
        failure.setattr(runtime.store, "update_session", interrupted)
        turn(runtime, "while clearing the switch fails", sid)
    assert log_of(paths, sid)[-1].entry.get("outcome") == "crashed"
    assert reset_notes(paths, sid) == switched["feedback"]
    turn(runtime, "once the switch can be cleared", sid)
    assert len(model.calls) == 2 and "reasoning" not in model.options[-1]
    assert reset_notes(paths, sid) == switched["feedback"]
    assert runtime.store.session(sid)["switch"] is None


@pytest.mark.parametrize("overrides, expected", [
    ({"model": "openai/plain-chat"}, "default"),
    ({"model": "openai/prism", "thinking_effort": "medium"}, "medium"),
])
def test_a_new_sessions_model_override_checks_inherited_effort(
    paths, tmp_path, overrides, expected,
):
    import settings
    from server.main import build_runtime
    from server.server import Server

    (paths.home / "config.toml").write_text(
        'model = "openai/prism-pro"\nthinking_effort = "xhigh"\n'
    )
    config = settings.Config()
    model = scripted(1)

    def make(sid, info, log=None, ask=None):
        return assembly.server_session(paths, sid, info, log=log, ask=ask,
                                       config=config, client=model, instructions=None)

    runtime = build_runtime(paths, make, config=config)
    runtime.services["mcp_servers"].door = None
    server = Server(runtime, paths)
    try:
        reply = server.answer({
            "message": "session/send", "id": "first", "text": "Hello", "source": "cli",
            "workspace": str(tmp_path), **overrides,
        })
        assert reply["ok"]
        sid = reply["session"]
        runs_with = runtime.runs_with(sid)
        assert runs_with["thinking_effort"] == expected
        runtime.start()
        assert runtime.wait(timeout=5)
        records = log_of(paths, sid)
        saved = records[0].entry.get("settings")
        assert saved["thinking_effort"] == expected
        assert len(model.calls) == 1 and records[-1].entry.get("outcome") == "answered"
        if expected == "default":
            assert "reasoning" not in model.options[0]
        else:
            assert model.options[0]["reasoning"]["effort"] == expected
        assert len(reset_notes(paths, sid)) == (1 if expected == "default" else 0)
    finally:
        runtime.stop()
        runtime.store.close()


def test_the_server_reads_and_sets_thinking_effort(make_runtime, paths):
    from server.server import Server

    runtime = make_runtime({"hello": scripted(1)})
    sid = turn(runtime, "hello")
    server = Server(runtime, paths)
    reply = server.answer({"message": "session/set", "session": sid,
                           "thinking_effort": "max"})
    assert reply["ok"] and reply["set"] == {"thinking_effort": "max"}
    reply = server.answer({"message": "session/read", "session": sid, "limit": 0})
    assert reply["ok"] and reply["records"] == []
    assert reply["runs_with"]["thinking_effort"] == "max"
    assert reply["earlier_count"] == len(log_of(paths, sid))
    refused = server.answer({"message": "session/set", "session": sid,
                             "thinking_effort": 3})
    assert not refused["ok"] and "each of its kind" in refused["error"]
    refused = server.answer({"message": "session/send", "id": "x", "text": "hi",
                             "source": "cli", "thinking_effort": 1})
    assert not refused["ok"] and "effort must be a string" in refused["error"]
