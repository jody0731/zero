"""Every limit live: a change to one of ZERO's limits reaches a
session already open at its next use, read where it is used, with no restart
and no new session. One check per limit, each on the part that uses it: the
tool, hook, model or server that read a copy before."""

import json
import time
from types import SimpleNamespace

import httpx2
import pytest
from openai import APIConnectionError

import assembly
import settings
import components.web.tool as web_tool
from components.context import room
from components.context.hooks import Context
from core import tools
from core.hooks import Retry, Stop
from dev.evalkit.scripted import ScriptedModel
from components.limits.repeats import RepeatGuard
from components.limits.stops import BrokenReplyLimit
from components.model.retry import ModelRetry
from server import runtime as rt
from server.main import build_runtime

# The first message, long enough for a search's snippet and a rewind's note
FIRST = " ".join(f"word{i}" for i in range(40)) + " needle " + " ".join(
    f"more{i}" for i in range(40))


def send(runtime, text, session=None, **fields):
    fields.setdefault("source", "cli")
    return runtime.admit(rt.Message(f"id-{time.monotonic_ns()}", text, session,
                                    **fields))


def run_until_idle(runtime):
    if not runtime.started:
        runtime.start()
    assert runtime.wait(timeout=10), "the runtime didn't go idle"


@pytest.fixture
def opened(paths, tmp_path):
    """A server on a config the test changes (`values`) and a session in it,
    open after two turns."""
    values = {**settings.DEFAULTS, "model": "scripted"}
    model = ScriptedModel([{"content": reply} for reply in
                           ("one", "two", "three", "four", "five")])
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    def config():
        return values

    def make(sid, info, log=None, ask=None):
        return assembly.server_session(
            paths, sid, info, log=log, ask=ask, config=config, client=model,
            fallback_client=ScriptedModel([]),
            instructions=None,
            workspace=workspace, workspace_writes=True,
        )

    runtime = build_runtime(paths, make, config=config)
    sid = send(runtime, FIRST, workspace=str(workspace))["session"]
    run_until_idle(runtime)
    send(runtime, "again", session=sid)
    run_until_idle(runtime)
    session = runtime.harness(sid)
    yield SimpleNamespace(values=values, runtime=runtime, sid=sid,
                          session=session, workspace=workspace)
    runtime.stop()


def hook(session, kind):
    return next(h for h in session.hooks.hooks if isinstance(h, kind))


def run_tool(opened, name, **args):
    """A call as the session makes it: its own tool context."""
    session = opened.session
    return tools.run(name, args, {**session.tool_context, "notes": {}}).text


def described(opened, name):
    """The tool's text as the model gets it at its next call."""
    schemas = {s["function"]["name"]: s for s in opened.session.tool_schemas()}
    return json.dumps(schemas[name])


def fetch_taken(opened, monkeypatch):
    """What a web fetch starts with: (seconds, bytes, redirects)."""
    taken = {}

    def get(web, url, seconds, most_bytes, redirects):
        taken.update(seconds=seconds, most_bytes=most_bytes,
                     redirects=redirects)
        raise web_tool.Refused("stopped by the test")

    monkeypatch.setattr(web_tool, "get", get)
    run_tool(opened, "fetch_url", url="https://example.com/")
    return taken


def failed_call(attempt):
    error = APIConnectionError(request=httpx2.Request("POST", "http://model/"))
    return SimpleNamespace(attempt=attempt, error=error)


# ------------------------------------------------------------ the checks
# Each: (a value other than the default, whether the open session uses it)


def jobs(o, mp, value):
    return o.session.tool_context["jobs"].limit == value


def subagent_depth(o, mp, value):
    return o.session.tool_context["session_subagents"].max_depth() == value


def bash_seconds(o, mp, value):
    return f"After {value} seconds" in described(o, "run_command")


def bash_kept(o, mp, value):
    out = run_tool(o, "run_command", command="seq 1 2000")
    return "characters cut" in out


def repeat_seconds(o, mp, value):
    guard = hook(o.session, RepeatGuard)
    guard.turn_start(None)
    call = SimpleNamespace(name="read_file", args={}, tool_entry=tools.entry_of("read_file"),
                           key=("read_file", "x"), notes={},
                           error=None, ran=True, step=SimpleNamespace(number=1))
    guard.after_tool(call)
    # A call this young runs again only under a tiny limit
    return guard.before_tool(call) is None


def file_megabytes(o, mp, value):
    big = o.workspace / "big.txt"
    big.write_text("x" * (2 << 20))
    out = run_tool(o, "read_file", path=str(big))
    return f"the file tools take {value} MB at most" in out


def web_seconds(o, mp, value):
    return fetch_taken(o, mp)["seconds"] == value


def web_megabytes(o, mp, value):
    return fetch_taken(o, mp)["most_bytes"] == value << 20


def web_redirects(o, mp, value):
    return fetch_taken(o, mp)["redirects"] == value


def web_results(o, mp, value):
    out = run_tool(o, "search_web", query="x", count=value + 1)
    return f"from 1 to {value}." in out


def compact_line(o, mp, value):
    line = hook(o.session, Context)._line(o.session)
    o.runtime.meter(o.sid)
    return line == value and o.runtime.state(o.sid).meter["line"] == value


def result_share(o, mp, value):
    told = hook(o.session, Context).notice("word " * 60_000, o.session)
    return f"tokens: {value}% of the" in (told or "")


def max_result_tokens(opened, monkeypatch, value):
    told = hook(opened.session, Context).notice("word " * 10_000, opened.session)
    if f"{value:,} tokens: the limit for one result" not in (told or ""):
        return False
    with monkeypatch.context() as edits:
        edits.setitem(opened.values, "result_share_percent", 1)
        assert result_share(opened, edits, 1)
        edits.setitem(opened.values, "result_share_percent", 15)
        edits.setitem(opened.values, "max_result_tokens", 0)
        assert result_share(opened, edits, 15)
    return True


def reply_room(o, mp, value):
    context = hook(o.session, Context)
    return room.reply_room(context._line(o.session), context.limits) == value


def handoff_room(o, mp, value):
    context = hook(o.session, Context)
    return room.handoff_room(context._line(o.session), context.limits) == value


def context_note(o, mp, value):
    mp.setitem(o.session.tool_context, "active_timeout_seconds", 600)
    # A turn more: the call before it read a few hundred tokens (the
    # scripted model's count), past a mark of 150 and far from the default
    send(o.runtime, "more", session=o.sid)
    run_until_idle(o.runtime)
    return any(r.entry.get("kind") == "context_size" for r in o.session.log.records())


def mcp_start(o, mp, value):
    # The session's door reads the settings as they stand
    return o.session.tool_context["mcp_servers"].limits[
        "mcp_start_seconds"] == value


def mcp_call(o, mp, value):
    return o.session.tool_context["mcp_servers"].limits[
        "mcp_call_seconds"] == value


def mcp_idle(o, mp, value):
    return o.session.tool_context["mcp_servers"].limits[
        "mcp_idle_seconds"] == value


def search_count(o, mp, value):
    return f"matches (default {value})" in described(o, "search_sessions")


def search_each_side(o, mp, value):
    return (f"on each side of around (default {value})"
            in described(o, "search_sessions"))


def snippet_words(o, mp, value):
    out = run_tool(o, "search_sessions", query="needle")
    # The match's snippet, the found word marked «so»
    snippet = next(line for line in out.splitlines() if "«needle»" in line)
    return len(snippet.split()) <= value + 1


def model_silence(o, mp, value):
    return o.session.model.silence() == value


def model_retries(o, mp, value):
    retry = hook(o.session, ModelRetry)
    return retry.model_error(failed_call(value)) is None


def model_retry_seconds(o, mp, value):
    retry = hook(o.session, ModelRetry).model_error(failed_call(0))
    return isinstance(retry, Retry) and 0.85 * value <= retry.delay <= 1.15 * value


def broken_replies(o, mp, value):
    limit = hook(o.session, BrokenReplyLimit)
    limit.turn_start(None)
    for _ in range(value):
        limit.after_model(SimpleNamespace(malformed=True))
    return isinstance(limit.step_end(None), Stop)


def consent_silence(o, mp, value):
    service = o.runtime.services["permissions"]
    # Made at a first check and kept for the server's life, by model
    consent = service.consents.setdefault(
        "scripted", service.make_consent("scripted"))
    return consent.asked.silence() == value


def attachment_file_limit(o, mp, value):
    file_bytes, _ = o.runtime.services["attachments"]._limits()
    return file_bytes == value * 1024 * 1024


def attachment_store_limit(o, mp, value):
    _, store_bytes = o.runtime.services["attachments"]._limits()
    return store_bytes == value * 1024 * 1024


def session_with_virtual_desktop(opened, monkeypatch):
    pool = opened.runtime.services["computer_use"].pool

    def desktop(surface, viewport):
        assert surface == "virtual"
        return SimpleNamespace(
            viewport=viewport, start=lambda: None, close=lambda: None, list_windows=list,
        )

    monkeypatch.setattr(pool, "desktop_factory", desktop)
    run_tool(opened, "desktop", action="list_windows")
    return pool.sessions[opened.sid]


def computer_idle_minutes(opened, monkeypatch, value):
    started_at = time.monotonic()
    session = session_with_virtual_desktop(opened, monkeypatch)
    finished_at = time.monotonic()
    idle_seconds = value * 60
    return started_at + idle_seconds <= session.expires_at["virtual"] <= finished_at + idle_seconds


def computer_viewport_width(opened, monkeypatch, value):
    session = session_with_virtual_desktop(opened, monkeypatch)
    return session.desktops["virtual"].viewport[0] == value


def computer_viewport_height(opened, monkeypatch, value):
    session = session_with_virtual_desktop(opened, monkeypatch)
    return session.desktops["virtual"].viewport[1] == value


CHECKS = {
    "max_jobs": (3, jobs),
    "max_subagent_depth": (1, subagent_depth),
    "command_foreground_seconds": (7, bash_seconds),
    "command_output_kept_chars": (1000, bash_kept),
    "repeat_after_seconds": (1e-9, repeat_seconds),
    "max_file_megabytes": (1, file_megabytes),
    "max_attachment_megabytes": (25, attachment_file_limit),
    "max_attachment_store_megabytes": (512, attachment_store_limit),
    "computer_idle_minutes": (1, computer_idle_minutes),
    "computer_viewport_width": (960, computer_viewport_width),
    "computer_viewport_height": (540, computer_viewport_height),
    "web_timeout": (9, web_seconds),
    "web_fetch_max_megabytes": (2, web_megabytes),
    "web_fetch_max_redirects": (2, web_redirects),
    "web_search_max_results": (20, web_results),
    "mcp_start_seconds": (12, mcp_start),
    "mcp_call_seconds": (90, mcp_call),
    "mcp_idle_seconds": (45, mcp_idle),
    "compact_at_tokens": (20_000, compact_line),
    "result_share_percent": (40, result_share),
    "max_result_tokens": (1_500, max_result_tokens),
    "reply_room_tokens": (1500, reply_room),
    "handoff_room_tokens": (1200, handoff_room),
    "context_note_every_tokens": (150, context_note),
    "session_search_count": (4, search_count),
    "session_search_each_side": (2, search_each_side),
    "session_search_snippet_words": (6, snippet_words),
    "model_silence_seconds": (11, model_silence),
    "model_retries": (1, model_retries),
    "model_retry_seconds": (5, model_retry_seconds),
    "max_broken_replies": (2, broken_replies),
    "consent_silence_seconds": (13, consent_silence),
}


def test_every_limit_is_a_shown_setting_with_a_check_here():
    limits = [s for s in settings.SETTINGS if s.group == "Limits"]
    assert {s.name for s in limits} == set(CHECKS)
    assert all(s.shown for s in limits)
    assert {s.name for s in limits} == set(assembly.DEFAULT_LIMITS)
    for name, (value, _) in CHECKS.items():
        assert value != settings.DEFAULTS[name], name
        assert settings.check(name, value) is None, name


@pytest.mark.parametrize("name", sorted(CHECKS))
def test_a_change_reaches_an_open_session_at_its_next_use(
    name, opened, monkeypatch,
):
    value, uses = CHECKS[name]
    assert not uses(opened, monkeypatch, value)
    opened.values[name] = value
    # The same session object, never built again
    assert opened.runtime.harness(opened.sid) is opened.session
    assert uses(opened, monkeypatch, value)


def test_max_result_tokens_accepts_zero_and_requires_a_value():
    assert settings.BY_NAME["max_result_tokens"].unset_means is None
    assert settings.check("max_result_tokens", None)
    assert settings.check("max_result_tokens", -1)
    assert settings.check("max_result_tokens", 0) is None


def test_the_fallback_model_is_read_when_a_call_fails(opened, discovered):
    """Not a limit, read the same way: the model a turn goes
    on with, from the settings at the time of failure."""
    assert opened.session.fallback() is None
    opened.values["fallback_model"] = "deepseek/swift"
    assert opened.session.fallback().name == "deepseek/swift"
    # The same model again: none to go on with
    opened.values["fallback_model"] = "scripted"
    assert opened.session.fallback() is None
