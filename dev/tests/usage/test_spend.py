"""A session's use (usage/): its working time, its calls' tokens and their
dollars, read from its log, and the `usage` tool that says it.

Nothing stops at a use: the spend limits are gone, and the homes that set
them still read.
"""

from sessions.entries import to_line
import json
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from datetime import datetime, timedelta

import pytest

import settings
from core import entries, replay, timeline
from core.asking import PARK
from helpers import entry_records
from helpers import bash
from components.usage.spend import (
    LogUse, Use, call_dollars, call_weighted_tokens, describe,
    dollars_text, open_seconds, TOKEN_WEIGHTS,
    turn_dollars, turn_weighted_tokens,
)


def test_subscription_keeps_weights_across_turns_and_subagents(
    make_runtime, paths, monkeypatch,
):
    from paths import models_file
    from dev.evalkit.scripted import ScriptedModel
    from test_runtime import run_until_idle, send

    monkeypatch.setenv("OPENAI_API_KEY", "fixture")
    paid = "paid/reply"
    subscription = "subscription/reply"
    reference = (0.4, 8, 40)
    money = 0.00592
    full = {"prompt_tokens": 1000, "cached_tokens": 800, "completion_tokens": 100}
    free = {"prompt_tokens": 0, "completion_tokens": 0}
    scripted = ScriptedModel([
        {**full, "tools": [("usage", {})]},
        {**free, "content": "Subscription work."},
        {**full, "content": "Paid work."},
    ])
    runtime = make_runtime({"verify": scripted})
    with models_file().open("a") as file:
        file.write(
            '\n[subscription]\nurl = "https://api.openai.com/v1"\n'
            'billing = "subscription"\nreference_price = [0.4, 8, 40]\ncontext_window = 1050000\n'
            '[paid]\nurl = "https://api.openai.com/v1"\n'
            'price = [0.4, 8, 40]\ncontext_window = 1050000\n',
        )
    sid = send(runtime, "verify", model=subscription, mode="full")["session"]
    run_until_idle(runtime)
    history = runtime.read_records(sid)
    settings = history[0].entry.get("settings")
    assert settings["billing"] == "subscription" and settings["price"] is None
    assert settings["context_limit"] == 1_050_000
    assert settings["reference_price"] == reference
    assert LogUse(runtime.log(sid).path).read().weighted_tokens == 680
    usage = runtime.services["session_usage"].session_usage(sid)
    assert usage["weighted_tokens"] == 680
    assert usage["dollars"] is None
    assert usage["summary"] == "680 weighted tokens · Cost unavailable"
    assert isinstance(usage["elapsed_seconds"], float) and usage["elapsed_seconds"] >= 0.0

    subagents = runtime.services["subagents"]
    estimates = []

    def record_estimate(title, task, row, *, parent_log, **_extra):
        estimates.append(row)
        return "child", None

    monkeypatch.setattr(subagents, "create", record_estimate)
    subagents.start(sid, runtime.harness(sid), "task", "fresh", "child", 1)
    runtime.set_session(sid, model=paid)
    send(runtime, "Switch to the paid connection", session=sid)
    assert runtime.wait(timeout=3)
    subagents.start(sid, runtime.harness(sid), "task", "fresh", "child", 1)
    assert len(estimates) == 2 and all("estimate_weighted_tokens" not in row for row in estimates)
    assert all("estimate_dollars" not in row for row in estimates)
    reopened = LogUse(runtime.log(sid).path).read()
    assert reopened.weighted_tokens == 1360 and reopened.dollars is None
    assert turn_dollars(runtime.read_records(sid)[len(history):], reference) == pytest.approx(money)


def test_a_calls_dollars_count_the_cache_and_a_fallback_at_its_own_price():
    price = (0.006, 0.3, 1.2)
    # 1M prompt tokens, 900k from the cache, and 10k written
    assert call_dollars(1_000_000, 900_000, 10_000, price) == pytest.approx(
        0.9 * 0.006 + 0.1 * 0.3 + 0.01 * 1.2)
    assert call_dollars(1_000, 0, 10, None) is None
    records = [
        {"type": "assistant", "prompt_tokens": 1_000_000, "cached_tokens": 0,
         "completion_tokens": 0},
        # On the fallback model, a local one with no price
        {"type": "assistant", "prompt_tokens": 1_000_000, "cached_tokens": 0,
         "completion_tokens": 0, "fallback": "spare-local"},
        {"type": "tool"},
    ]
    assert turn_dollars(entry_records(records), price) is None
    assert turn_dollars(entry_records(records), price, [0, 0, 0]) == pytest.approx(0.3)


def test_subscription_fallback_counts_tokens_without_a_usd_estimate():
    reference = [0.4, 8, 40]
    records = entry_records([{
        "type": "assistant", "fallback": "fixture/subscription",
        "billing": "subscription", "price": None, "reference_price": reference,
        "prompt_tokens": 1000, "cached_tokens": 800, "completion_tokens": 100,
    }])
    primary = [1, 2, 3]
    assert turn_weighted_tokens(records) == 680
    assert turn_dollars(records, primary) is None


def test_token_weights_are_universal_even_for_free_calls():
    assert TOKEN_WEIGHTS == (0.1, 4.0)
    assert call_weighted_tokens(1, 0, 0) == 1
    assert call_weighted_tokens(1, 1, 0) == 0.1
    assert call_weighted_tokens(0, 0, 1) == 4
    assert call_dollars(1, 1, 1, [0, 0, 0]) == 0


def test_a_calls_weighted_tokens_count_each_kind_at_its_weight():
    assert call_weighted_tokens(100, 100, 1) == 14
    assert call_weighted_tokens(210_000, 193_200, 3_100) == pytest.approx(
        193_200 / 10 + 16_800 + 3_100 * 4)
    records = [
        {"type": "assistant", "prompt_tokens": 1_000, "cached_tokens": 500,
         "completion_tokens": 100},
        # On the fallback model, a local one with no price
        {"type": "assistant", "prompt_tokens": 1_000, "cached_tokens": 500,
         "completion_tokens": 100, "fallback": "spare-local"},
        {"type": "tool"},
    ]
    assert turn_weighted_tokens(entry_records(records)) == (50 + 500 + 400) * 2


def test_identical_budgets_do_not_imply_identical_bills():
    assert call_weighted_tokens(1_000, 0, 0) == call_weighted_tokens(0, 0, 250)
    price = (0.4, 8, 40)
    assert call_dollars(1_000, 0, 0, price) == 0.008
    assert call_dollars(0, 0, 250, price) == 0.01
    assert call_dollars(1_000, 0, None, price) is None


def test_a_use_reads_as_minutes_tokens_the_caches_share_and_their_weight():
    use = Use(seconds=725, weighted_tokens=33_064, prompt_tokens=210_000,
              cached_tokens=193_200, completion_tokens=3_100)
    assert describe(use) == ("12 min, 210,000 tokens in (92% from the cache) "
                             "and 3,100 out: 33,064 weighted tokens")
    assert "$" not in describe(use)
    assert describe(Use(seconds=2 * 3600 + 5 * 60)) == (
        "2 h 5 min, 0 weighted tokens")
    # Short uses to the second or the tenth: just past an estimate reads so
    assert describe(Use(seconds=45)) == "45 s, 0 weighted tokens"
    assert describe(Use(seconds=150)) == "2.5 min, 0 weighted tokens"


def test_start_tools_expose_actual_limits_and_reject_guesses():
    from core import tools

    for name in ("start_subagent", "run_command", "job"):
        schema = tools.entry_of(name)["schema"]["function"]["parameters"]
        assert set(schema["properties"]).isdisjoint({"minutes", "weighted_tokens", "expect_minutes"})
        assert not any(k.startswith("estimated_") for k in schema["properties"])
        assert tools.check_problem(name, '{"expect_minutes":2}')[1]
    props = tools.entry_of("start_subagent")["schema"]["function"]["parameters"]["properties"]
    assert "timeout_seconds" not in props
    assert props["turn_timeout_seconds"]["type"] == "number"
    assert props["budget_weighted_tokens"]["type"] == "integer"


def test_dollars_under_a_cent_read_to_their_first_two_figures():
    # On the user's screens: a round's first call costs a fraction of a cent
    assert dollars_text(0) == "$0.00"
    assert dollars_text(0.0017) == "$0.0017"
    assert dollars_text(0.000172) == "$0.00017"
    assert dollars_text(0.0099) == "$0.0099"
    assert dollars_text(0.084) == "$0.08"
    assert dollars_text(1234.5) == "$1,234.50"
    assert (Use(1, 2, 3, 4, 5) + Use(1, 1, 1, 1, 1)) == Use(2, 3, 4, 5, 6)


def at(minutes):
    start = datetime(2026, 11, 9, 8, 0).astimezone()
    return (start + timedelta(minutes=minutes)).isoformat()


def write(path, records):
    with open(path, "a") as f:
        for record in entry_records(records):
            f.write(json.dumps(to_line(record)) + "\n")


def call(seq, minutes, prompt, cached=0, completion=0):
    return {"seq": seq, "type": "assistant", "time": at(minutes),
            "prompt_tokens": prompt, "cached_tokens": cached,
            "completion_tokens": completion}


def test_a_logs_use_is_read_as_it_grows_its_copied_part_left_out(tmp_path):
    path = tmp_path / "s.jsonl"
    price = [1.0, 2.0, 4.0]
    write(path, [
        # A fork's header: records 2-4 are its parent's
        {"seq": 1, "type": "session", "time": at(0), "settings": {"price": price},
         "forked_from": {"session": "p", "seq": 4}},
        {"seq": 2, "type": "user", "text": "theirs", "time": at(0)},
        call(3, 1, 1_000_000),
        {"seq": 4, "type": "turn_end", "outcome": "answered", "time": at(2), "agent_seconds": 120},
        {"seq": 5, "type": "user", "text": "mine", "time": at(10)},
        call(6, 11, 1_000_000, 500_000, 1_000_000),
        {"seq": 7, "type": "turn_end", "outcome": "answered", "time": at(13), "agent_seconds": 180},
    ])
    reader = LogUse(path)
    use = reader.read()
    assert use.seconds == 180 and use.prompt_tokens == 1_000_000
    assert use.weighted_tokens == pytest.approx(50_000 + 500_000 + 4_000_000)
    assert use.dollars == 5.5
    # The open turn counts its calls and its time so far
    write(path, [{"seq": 8, "type": "user", "text": "more", "time": at(20)},
                 call(9, 21, 1_000)])
    use = reader.read(now=at(25))
    assert use.seconds == 180 + 300 and use.prompt_tokens == 1_001_000
    # A half-written line waits for its end
    with open(path, "a") as f:
        f.write('{"seq": 10, "type": "turn_')
    assert reader.read(now=at(25)) == use


def test_the_kept_readers_have_a_cap_and_drop_the_longest_unread(
        tmp_path, monkeypatch):
    from components.usage import spend
    monkeypatch.setattr(spend, "READERS", {})
    monkeypatch.setattr(spend, "READERS_KEPT", 2)
    paths = [tmp_path / f"{n}.jsonl" for n in range(3)]
    for path in paths:
        write(path, [{"seq": 1, "type": "session", "time": at(0)}])
    spend.log_use(paths[0])
    spend.log_use(paths[1])
    # The first log read again, so the second is the longest unread
    spend.log_use(paths[0])
    spend.log_use(paths[2])
    assert list(spend.READERS) == [str(paths[0]), str(paths[2])]


def test_current_usage_reads_without_writing(tmp_path):
    from components.usage.spend import log_use

    path = tmp_path / "usage.jsonl"
    write(path, [
        {"seq": 1, "type": "session", "time": at(0)},
        {"seq": 2, "type": "user", "text": "Earlier", "time": at(1)},
        call(3, 2, 100, 10, 5),
        {"seq": 4, "type": "turn_end", "outcome": "answered", "time": at(3), "agent_seconds": 120},
    ])
    original = path.read_bytes()
    assert log_use(path) == Use(120, 111, 100, 10, 5, None)
    assert path.read_bytes() == original


def test_an_open_turns_waits_on_the_user_dont_count():
    records = [{"type": "user", "time": at(0)},
               {"type": "answer", "time": at(70), "waited": 3600}]
    assert open_seconds(entry_records(records), now=at(75)) == 15 * 60


def earlier(session, seconds):
    """The log as if written `seconds` earlier: the time since then passed
    while the turn waited (on the user, or a server that was down)."""
    lines = []
    for record in session.log.records():
        at = datetime.fromisoformat(record.time) - timedelta(seconds=seconds)
        line = to_line(record)
        line["entry"]["created_at"] = at.isoformat(timespec="seconds")
        lines.append(json.dumps(line))
    session.log.path.write_text("\n".join(lines) + "\n")
    session.entries = replay.replay(session.log.records())


def answer_yes(session):
    ask = timeline.parked_ask(session.log.records()).entry
    turn = session.reply({"ask": ask.get("ask"), "yes": True, "inbox": None,
                          "source": "terminal", "text": "yes", "consent": None})
    return session.run(turn)


def test_the_users_waits_never_count_as_the_turns_minutes(scripted):
    asked = ("echo a", "echo b")
    session, _ = scripted(
        [bash("echo a"), bash("echo b"), bash("echo c"), {"content": "done"}],
        ask=PARK, ask_when=lambda call: call.args.get("command") in asked,
    )
    assert session.run_turn("q") == "waiting"
    # The user answers an hour later, then at once
    earlier(session, 3600)
    assert answer_yes(session) == "waiting"
    assert answer_yes(session) == "answered"
    end = session.log.records()[-1].entry
    assert end.get("agent_seconds") < 60 and end.get("wait_seconds") >= 3600


def test_a_turn_resumed_after_a_restart_keeps_its_minutes(scripted):
    session, _ = scripted([{"content": "x"}])
    session.open_turn("q")
    # 40 minutes of work, then the server was down for an hour
    earlier(session, 40 * 60)
    session.write("note", kind="worked", text="[40 minutes of work]")
    earlier(session, 3600)
    turn = session.resume()
    assert 39 * 60 <= turn.agent_seconds() <= 41 * 60
    assert session.run(turn) == "answered"


def test_the_usage_tool_says_this_turns_and_the_sessions(scripted):
    session, _ = scripted([
        {"content": "first"},
        {"tools": [("usage", {})], "prompt_tokens": 1000, "cached_tokens": 900,
         "completion_tokens": 10},
        {"content": "done"},
    ])
    session.run_turn("q")
    session.run_turn("how much?")
    [result] = [r.entry.get("result") for r in session.log.records()
                if entries.has(r.entry, "tool_result")]
    lines = result.split("\n")
    assert re.match(r"This turn: \d+ s, 1,000 tokens in \(90% from the "
                    r"cache\) and 10 out: 230 weighted tokens\.$", lines[0])
    # The first turn's one call counts too (the scripted model's 100 in)
    assert re.match(r"This session in all: \d+ s, 1,100 tokens in", lines[1])
    # The context as that call's server counted it, and a step's reading
    assert lines[2] == ("The context now: 1,000 tokens; a step reads it "
                        "again for 100 weighted tokens.")
    line = session.tool_context["compaction_line"]()
    assert lines[3:] == [f"Auto-compaction line: {line:,} tokens ({line - 1000:,} tokens left)."]


def test_usage_names_active_session_ceilings(scripted):
    session, _ = scripted([{"tools": [("usage", {})]}, {"content": "ok"}])
    session.tool_context.update(active_budget_weighted_tokens=6000, active_timeout_seconds=90)
    session.run_turn("Show usage")
    [text] = [r.entry.get("result") for r in session.log.records()
              if entries.has(r.entry, "tool_result")]
    assert "budget_weighted_tokens: 6,000." in text
    assert "turn_timeout_seconds: 90." in text


# ------------------------------------------------------------ old homes


def test_old_spend_limits_still_read_and_the_next_save_drops_them(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text("max_steps = 20\nmax_seconds = 600\n"
                    "standing_budget_minutes = 30\n"
                    "standing_budget_dollars = 1.5\nmax_jobs = 3\n")
    loaded = settings.load(path)
    assert loaded["max_jobs"] == 3
    assert not {"max_steps", "max_seconds", "standing_budget_minutes",
                "standing_budget_dollars"} & set(loaded)
    settings.save(loaded, path)
    assert "budget" not in path.read_text()
    assert "max_jobs = 3" in path.read_text()


def test_a_sessions_old_limits_are_left_out(scripted):
    session, _ = scripted([{"content": "done"}], max_seconds=90, max_steps=7,
                          standing_budget_dollars=1.0)
    assert session.run_turn("q") == "answered"
    assert not {"max_seconds", "max_steps", "standing_budget_dollars"} & set(
        session.settings)


def test_the_measured_use_names_both_time_and_weighted_tokens():
    from components.usage.spend import Use, describe

    for seconds, duration in [(32, "32 s"), (60, "1.0 min"), (780, "13 min")]:
        use = Use(seconds=seconds, weighted_tokens=900_000)
        assert describe(use).startswith(duration)
        assert describe(use).endswith("900,000 weighted tokens")
        assert "estimate" not in describe(use)


def test_log_use_report_and_read_prefix_clamp_damaged_open_turn_at_cutoff(tmp_path):
    from components.usage.spend import LogUse, log_use_report
    from sessions.log import Log

    log = Log(tmp_path / "damaged.jsonl")
    log.append("session", model="scripted", mode="workspace", time="2026-11-30T10:00:00-05:00")
    log.append("user", text="Start.", inbox="m1", source="cli", time="2026-11-30T10:00:00-05:00")
    log.append(
        "assistant", step=1, prompt_tokens=20, completion_tokens=5,
        time="2026-11-30T10:01:00-05:00",
        entries=(entries.make("text", fields={"text": "Working."}),),
    )
    with log.path.open("ab") as stream:
        stream.write(b'{"broken":\n')

    # Bounded report at 10:30 clamps at last readable record (10:01 -> 60s, not 1800s).
    use_late, missing, damaged = log_use_report(log.path, until="2026-11-30T10:30:00-05:00")
    assert not missing and damaged
    assert use_late.seconds == 60.0

    # Earlier bound (10:00:30) keeps the earlier bound rather than advancing to cutoff_at (10:01:00).
    use_early, missing, damaged = log_use_report(log.path, until="2026-11-30T10:00:30-05:00")
    assert not missing and damaged
    assert use_early.seconds == 30.0

    # Unbounded LogUse.read with an earlier `now` also clamps to min(now, cutoff_at).
    reader = LogUse(log.path)
    assert reader.read(now="2026-11-30T10:00:30-05:00").seconds == 30.0
    assert reader.damaged
    reader_late = LogUse(log.path)
    assert reader_late.read(now="2026-11-30T10:30:00-05:00").seconds == 60.0


@pytest.mark.parametrize("cutoff", [None, at(5)], ids=["live", "cutoff"])
def test_log_use_report_keeps_one_snapshot_during_concurrent_append(tmp_path, monkeypatch, cutoff):
    from components.usage.spend import log_use_report
    from sessions.entries import build_record, encode_record

    path = tmp_path / "concurrent.jsonl"
    write(path, [
        {"seq": 1, "type": "session", "time": at(0)},
        {"seq": 2, "type": "user", "time": at(0), "text": "First task."},
        call(3, 1, 100, 10, 5),
        {"seq": 4, "type": "turn_end", "outcome": "answered", "time": at(1), "agent_seconds": 9},
    ])
    start = encode_record(build_record(5, "user", recorded_at=at(2), fields={"text": "Next task."}))
    end = encode_record(build_record(
        6, "turn_end", recorded_at=at(3), fields={"outcome": "answered", "agent_seconds": 7},
    ))
    with path.open("ab") as stream:
        stream.write(start[:-1])

    captured = threading.Event()
    appended = threading.Event()
    open_path = Path.open
    reads = []

    class Reader:
        def __init__(self, stream):
            self.stream = stream

        def __enter__(self):
            self.stream.__enter__()
            return self

        def __exit__(self, *exception):
            return self.stream.__exit__(*exception)

        def __getattr__(self, name):
            return getattr(self.stream, name)

        def read(self, *args):
            data = self.stream.read(*args)
            reads.append(len(data))
            captured.set()
            assert appended.wait(timeout=3)
            return data

    def open_during_append(file, mode="r", *args, **kwargs):
        stream = open_path(file, mode, *args, **kwargs)
        return Reader(stream) if file == path and mode == "rb" else stream

    def append():
        assert captured.wait(timeout=3)
        with open_path(path, "ab") as stream:
            stream.write(start[-1:] + end)
        appended.set()

    with monkeypatch.context() as reading:
        reading.setattr(Path, "open", open_during_append)
        with ThreadPoolExecutor(max_workers=1) as writer:
            work = writer.submit(append)
            use, missing, damaged = log_use_report(path, now=at(5), until=cutoff)
            work.result(timeout=3)
    assert len(reads) == 1
    assert (use, missing, damaged) == (Use(9, 111, 100, 10, 5, None), False, True)
    assert log_use_report(path, now=at(5), until=cutoff) == (Use(16, 111, 100, 10, 5, None), False, False)


@pytest.mark.parametrize("cutoff", [None, at(5)], ids=["live", "cutoff"])
def test_log_use_report_never_drops_subtotals_as_whitespace_keeps_arriving(tmp_path, monkeypatch, cutoff):
    from components.usage.spend import log_use_report

    path = tmp_path / "whitespace.jsonl"
    write(path, [
        {"seq": 1, "type": "session", "time": at(0)},
        {"seq": 2, "type": "user", "time": at(0), "text": "First task."},
        call(3, 1, 100, 10, 5),
        {"seq": 4, "type": "turn_end", "outcome": "answered", "time": at(1), "agent_seconds": 9},
    ])
    with path.open("ab") as stream:
        stream.write(b"broken complete line\n")
    read_prefix = timeline.read_prefix
    snapshots = []

    def append_during_parse(data, *args, **kwargs):
        snapshots.append(data)
        with path.open("ab") as stream:
            stream.write(b" \t\n")
        return read_prefix(data, *args, **kwargs)

    monkeypatch.setattr(timeline, "read_prefix", append_during_parse)
    for _ in range(8):
        assert log_use_report(path, now=at(5), until=cutoff) == (Use(9, 111, 100, 10, 5, None), False, True)
    assert len(snapshots) == 8
    assert len(snapshots[-1]) - len(snapshots[0]) == 7 * len(b" \t\n")


@pytest.mark.parametrize("line", [b'{"type": "junk"}\n', b'{"type": "session", "format": 10}\n'])
def test_log_use_reports_mid_log_damage_before_and_after_its_receipt(tmp_path, line):
    from components.usage.spend import log_use_report
    from sessions import repair
    from sessions.log import Log

    log = Log(tmp_path / "damaged.jsonl")
    log.append("session", time=at(0))
    log.append("user", text="Calculate.", inbox="turn", time=at(0))
    log.append("assistant", time=at(1), completion_tokens=7)
    log.append_repair(line)

    def reports():
        return [log_use_report(log.path, now=at(5), until=cutoff) for cutoff in (None, at(5))]

    expected = Use(seconds=60, weighted_tokens=28, completion_tokens=7, dollars=None)
    assert reports() == [(expected, False, True)] * 2
    repair.record_failure(log, "turn", "Damaged record",
                          ending={"outcome": "crashed", "agent_seconds": 60})
    assert reports() == [(expected, False, False)] * 2


@pytest.mark.parametrize("trailing_line", ["none", "whitespace", "record"])
def test_live_usage_discards_the_cached_total_when_an_in_place_rewrite_grows(tmp_path, trailing_line):
    from components.usage.spend import log_use_report
    from sessions.log import Log

    path = tmp_path / "rewritten.jsonl"
    log = Log(path)
    log.append("session", time=at(0))
    log.append("user", text="Work", time=at(0))
    log.append("turn_end", outcome="answered", agent_seconds=19, time=at(1))
    if trailing_line == "whitespace":
        log.append_repair(b" \t\n")
    elif trailing_line == "record":
        log.append("note", time=at(2), text="This record is unchanged.")
    assert log_use_report(path, now=at(5)) == (Use(seconds=19), False, False)
    old = path.stat()
    original = path.read_bytes()
    replaced = original.replace(b'"agent_seconds": 19', b'"agent_seconds": 39', 1)
    assert replaced != original and len(replaced) == len(original)
    if trailing_line != "none":
        assert replaced.splitlines(keepends=True)[-1] == original.splitlines(keepends=True)[-1]
    path.write_bytes(replaced + b'{"seq":')
    rewritten = path.stat()
    assert rewritten.st_ino == old.st_ino and rewritten.st_size >= old.st_size

    expected = (Use(seconds=39), False, True)
    assert LogUse(path).read_report(now=at(5)) == expected
    assert log_use_report(path, now=at(5)) == expected
    assert log_use_report(path, until=at(5)) == expected


def test_budget_limit_sync_timeout_check_stops_descendants_once():
    """When synchronous _check_timeout wins before the background timer fires,
    stop_subtree_on_timeout must still run exactly once for that turn."""
    import threading
    from types import SimpleNamespace

    from components.usage.hooks import BudgetLimit
    from core.hooks import Stop

    stopped_calls = []
    elapsed = [0.05]

    def make_turn():
        control = SimpleNamespace(
            stop=threading.Event(),
            stop_outcome=None,
            stop_detail=None,
        )
        session = SimpleNamespace(
            tool_context={
                "stop_subtree_on_timeout": lambda: stopped_calls.append(len(stopped_calls) + 1),
            },
            log=SimpleNamespace(unfinished_turn=lambda: ()),
            settings={},
        )
        return SimpleNamespace(
            control=control,
            session=session,
            agent_seconds=lambda: elapsed[0],
            weighted_tokens=0.0,
        )

    hook = BudgetLimit(timeout_seconds=0.4)
    turn1 = make_turn()
    hook.turn_start(turn1)
    # Synchronous check wins BEFORE the 0.35s timer fires.
    elapsed[0] = 0.5
    step = SimpleNamespace(turn=turn1)
    result = hook.before_model(step)
    assert isinstance(result, Stop)
    assert result.outcome == "timed_out"
    assert len(stopped_calls) == 1
    assert turn1.control.stop.is_set()
    assert turn1.control.stop_outcome == "timed_out"

    # A second synchronous check in the same turn is idempotent (no duplicate subtree stop).
    result2 = hook.step_end(step)
    assert isinstance(result2, Stop)
    assert len(stopped_calls) == 1
    hook.turn_end(turn1)

    # Even if we wait past the original timer deadline, no stale timer fires.
    import time
    time.sleep(0.45)
    assert len(stopped_calls) == 1

    # Starting a fresh turn resets expiry cleanly so the next turn can expire independently.
    elapsed[0] = 0.05
    turn2 = make_turn()
    hook.turn_start(turn2)
    elapsed[0] = 0.6
    result3 = hook.before_model(SimpleNamespace(turn=turn2))
    assert isinstance(result3, Stop)
    assert len(stopped_calls) == 2
    hook.turn_end(turn2)


def test_budget_limit_remaining_timeout_seconds_tracks_active_turn_and_clears_on_park_or_end():
    """`_remaining_timeout_seconds` returns exact monotonic remaining time while
    a turn is active and None when idle, parked, or ended (so fallback reads log)."""
    import threading
    from types import SimpleNamespace

    from components.usage.hooks import BudgetLimit

    elapsed = [0.25]
    turn = SimpleNamespace(
        control=SimpleNamespace(stop=threading.Event(), stop_outcome=None, stop_detail=None),
        session=SimpleNamespace(
            tool_context={},
            log=SimpleNamespace(unfinished_turn=lambda: ()),
            settings={},
        ),
        agent_seconds=lambda: elapsed[0],
        weighted_tokens=0.0,
    )
    hook = BudgetLimit(timeout_seconds=1.5)
    assert hook._remaining_timeout_seconds() is None
    hook.turn_start(turn)
    assert hook._remaining_timeout_seconds() == pytest.approx(1.25)
    elapsed[0] = 0.75
    assert hook._remaining_timeout_seconds() == pytest.approx(0.75)
    hook.turn_parked(turn)
    assert hook._remaining_timeout_seconds() is None
    hook.turn_start(turn)
    assert hook._remaining_timeout_seconds() == pytest.approx(0.75)
    hook.turn_end(turn)
    assert hook._remaining_timeout_seconds() is None
