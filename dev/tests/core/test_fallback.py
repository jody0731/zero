"""The fallback model (core/loop.py, `fallback_model`).

When the session's model fails past its retries, the rest of the turn goes
on with the fallback model, said in a note; the next turn runs on the
session's own model again, said in a note too. The fallback's calls are
marked, so their price and window are its own.
"""

from core import entries
import httpx2
from helpers import saved_turn
from openai import APIConnectionError

from core import loop
from components.context.hooks import Context

REQUEST = httpx2.Request("POST", "http://localhost:11434/v1/chat/completions")
DOWN = APIConnectionError(request=REQUEST)


def bash(command):
    return {"tools": [("run_command", {"command": command})]}


def notes(session, kind):
    return [r for r in session.log.records()
            if entries.has(r.entry, "note") and r.entry.get("kind") == kind]


def test_a_turn_whose_model_fails_goes_on_with_the_fallback(scripted):
    session, model = scripted(
        [{"raise": DOWN}, {"raise": DOWN}], model_retries=1,
        fallback=[bash("echo 1"), {"content": "done"}],
    )
    assert session.run_turn("q") == "answered"
    assert saved_turn(session)["answer"] == "done"
    assert len(model.calls) == 2
    spare = session.scripted_fallback
    assert spare.models == ["scripted-spare"] * 2
    text = loop.prompts.PROMPTS.notice("fallback", main="scripted", fallback="scripted-spare",
                                error="APIConnectionError: Connection error.")
    assert [n.entry.get("text") for n in notes(session, "fallback")] == [text]
    # The fallback is shown what the session's model was, and the note
    assert spare.calls[0][:-1] == model.calls[0]
    assert spare.calls[0][-1] == {"role": "user", "content": text}
    replies = [
        r for r in session.log.records() if entries.has(r.entry, "assistant_reply")
    ]
    assert [r.entry.get("fallback") for r in replies] == ["scripted-spare"] * 2


def test_the_next_turn_runs_on_the_sessions_model_again(scripted):
    session, model = scripted(
        [{"raise": DOWN}, {"raise": DOWN}, {"content": "back"}],
        model_retries=1, fallback=[{"content": "first"}],
    )
    session.run_turn("q")
    assert session.run_turn("again") == "answered"
    assert saved_turn(session, -1)["answer"] == "back"
    assert session.model is session.main_model
    main_again = notes(session, "main_again")
    assert [n.entry.get("text") for n in main_again] == [
        loop.prompts.PROMPTS.notice("main_again", main="scripted")]
    # Said once: a third turn needs no note
    model.script.append({"content": "still"})
    session.run_turn("third")
    assert len(notes(session, "main_again")) == 1
    last = [
        r for r in session.log.records() if entries.has(r.entry, "assistant_reply")
    ][-1]
    assert "fallback" not in (last.entry.fields or {})


def test_a_fallback_that_fails_too_ends_the_turn(scripted):
    session, _ = scripted(
        [{"raise": DOWN}, {"raise": DOWN}], model_retries=1,
        fallback=[{"raise": DOWN}, {"raise": DOWN}],
    )
    assert session.run_turn("q") == "model_error"
    assert len(notes(session, "fallback")) == 1


def test_a_session_with_no_fallback_ends_as_before(scripted):
    session, _ = scripted([{"raise": DOWN}, {"raise": DOWN}], model_retries=1)
    assert session.run_turn("q") == "model_error"
    assert notes(session, "fallback") == []


def test_on_the_fallback_the_context_line_is_under_its_window(scripted, discovered):
    session, _ = scripted(
        [{"raise": DOWN}, {"raise": DOWN}], model_retries=1,
        fallback=[{"content": "done"}],
        fallback_model="deepseek/swift",
    )
    hook = next(h for h in session.hooks.hooks if isinstance(h, Context))
    before = hook._line(session)
    session.run_turn("q")
    # Still on the fallback until the next turn opens
    assert session.model is session.fallback()
    assert hook._line(session) > before
