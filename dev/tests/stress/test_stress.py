"""The stress run's own code, without a server: its numbers, the model
server's script and stream, the probes' timers and the comparison
(dev/stress/; as OpenClaw tests its bench's summaries and budgets)."""

import asyncio
import json
import os
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from dev.stress import model_server, probes, report, run as stress_run
from dev.stress.stats import nearest_rank, summary, worst_each_second


def test_percentiles_are_by_nearest_rank():
    values = list(range(1, 101))
    assert nearest_rank(values, 50) == 50
    assert nearest_rank(values, 95) == 95
    assert nearest_rank(values, 99) == 99
    assert nearest_rank([7], 99) == 7
    found = summary([3.0, 1.0, 2.0, float("nan")])
    assert found["count"] == 3
    assert (found["p50"], found["max"], found["total"]) == (2.0, 3.0, 6.0)
    assert summary([]) is None


def test_each_second_keeps_its_worst():
    rows = [(10.2, 0.1), (10.9, 0.5), (11.1, 0.2), (13.0, 0.05)]
    assert worst_each_second(rows, 10.0) == [(0, 0.5), (1, 0.2), (3, 0.05)]


def request(*messages, tools=None, system="You are ZERO."):
    return {"messages": [{"role": "system", "content": system}, *messages],
            "tools": tools or []}


def user(text):
    return {"role": "user", "content": text}


def assistant(text="..."):
    return {"role": "assistant", "content": text}


def tool(text="ok"):
    return {"role": "tool", "content": text}


def test_a_plain_turn_runs_a_command_then_answers():
    turn = user("LOAD-TURN plain s3-t0")
    kind, first = model_server.reply_for(request(turn))
    assert kind == "agent"
    assert first["calls"] == [("run_command", {"command": model_server.COMMAND})]
    _, second = model_server.reply_for(request(turn, assistant(), tool()))
    assert second == {"content": "DONE s3-t0", "calls": []}


def test_a_subagent_turn_starts_one_and_waits_for_its_report():
    turn = user("LOAD-TURN subagent s1-t2")
    steps = [turn, assistant(), tool()]
    _, started = model_server.reply_for(request(*steps))
    name, args = started["calls"][0]
    assert name == "start_subagent"
    assert args["task"].startswith("LOAD-SUB s1-t2")
    steps += [assistant(), tool("s9")]
    _, waiting = model_server.reply_for(request(*steps))
    assert waiting["calls"] == [("wait", {"wait_seconds": 120})]
    steps += [assistant(), tool("held"), user("Subagent s9 ended: SUB-DONE s1-t2")]
    _, done = model_server.reply_for(request(*steps))
    assert done["content"] == "DONE s1-t2"


def test_a_subagent_whose_message_quotes_its_parent_acts_as_a_subagent():
    first = user('You are a subagent of session x ("LOAD-TURN subagent s1-t2").'
                 "\n\nYour task:\nLOAD-SUB s1-t2: run one command, then answer.")
    kind, reply = model_server.reply_for(request(first))
    assert kind == "subagent"
    assert reply["calls"][0][0] == "run_command"
    _, done = model_server.reply_for(request(first, assistant(), tool()))
    assert done["content"] == "SUB-DONE s1-t2"


def test_a_reply_streams_as_the_chat_completions_api_does():
    reply = {"content": "Running it.", "calls": [("run_command", {"command": "ls"})]}
    found = model_server.chunks(reply, "scripted", 1)
    text = "".join(c["choices"][0]["delta"].get("content") or "" for c in found
                   if c["choices"])
    assert text == "Running it."
    arguments = "".join(
        c["choices"][0]["delta"]["tool_calls"][0]["function"]["arguments"]
        for c in found if c["choices"] and "tool_calls" in c["choices"][0]["delta"])
    assert json.loads(arguments) == {"command": "ls"}
    assert found[-2]["choices"][0]["finish_reason"] == "tool_calls"
    assert found[-1]["usage"]["prompt_tokens"] > 0


def test_the_scripted_model_streams_plain_reply_text():
    writer = Mock(drain=AsyncMock())
    server = model_server.ModelServer(0, 0)
    body = request(user("LOAD-TURN plain s3"), assistant(), tool())
    asyncio.run(server.stream(writer, body))
    lines = [call.args[0] for call in writer.write.call_args_list]
    chunks = [json.loads(line[6:]) for line in lines[1:-1]]
    text = "".join(c["choices"][0]["delta"].get("content", "") for c in chunks
                   if c["choices"])
    assert text == "DONE s3"


def samples_of(stage):
    return [row for row in probes.RECORDER.samples().get(stage, [])]


def test_a_timed_lock_records_its_wait_and_hold_under_a_condition():
    lock = probes.TimedLock("a test's lock")
    changed = threading.Condition(lock)
    done = []

    def later():
        with changed:
            done.append(True)
            changed.notify_all()

    before = len(samples_of("locks: a test's lock, hold"))
    with changed:
        threading.Thread(target=later).start()
        assert changed.wait_for(lambda: done, timeout=5)
    waits = samples_of("locks: a test's lock, wait")
    holds = samples_of("locks: a test's lock, hold")
    assert len(holds) - before >= 3
    assert all(row[1] >= 0 for row in waits + holds)
    assert not lock.locked()


def test_a_span_records_wall_and_cpu():
    def busy(seconds):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            pass
        return "done"

    timed = probes.span("tests: busy", busy)
    assert timed(0.02) == "done"
    at, wall, cpu = samples_of("tests: busy")[-1]
    assert wall >= 0.02
    assert 0 < cpu <= wall + 0.01


def level(load, count=100, sent=None, **p95s):
    found = {"load": load, "stages": {
        name.replace("_", " "): {"p50": v, "p95": v, "p99": v, "max": v,
                                 "count": count, "mean": v, "total": v}
        for name, v in p95s.items()}}
    if sent is not None:
        found.update(seconds=10.0, checks={"turns_sent": sent})
    return found


def run(*levels):
    return {"levels": list(levels)}


def test_the_gate_names_a_stage_past_the_worst_before_in_every_after():
    first = run(level(10, **{"locks:_wait": 0.010, "logs:_write": 0.004}))
    second = run(level(10, **{"locks:_wait": 0.014, "logs:_write": 0.003}))
    after = run(level(10, **{"locks:_wait": 0.018, "logs:_write": 0.020}))
    # Past in one after, not in the other: noise, not past
    calm = run(level(10, **{"locks:_wait": 0.030, "logs:_write": 0.004}))
    found = report.gate([first, second], [after, calm])
    assert found["past"] == [] and found["screen"] == []
    found = report.gate([first, second], [after])
    assert found["past"] == [(10, "logs: write", 0.004, [0.020])]


def test_the_full_screens_loop_is_held_to_a_fixed_limit_not_the_before():
    stage = "drawing: the loop's wait, a session's view"
    before = run(level(200, **{stage: 0.001}))
    within = run(level(200, **{stage: 0.020}))
    assert report.gate([before], [within, within])["screen"] == []
    past = run(level(200, **{stage: 0.040}))
    assert report.gate([before], [past, past])["screen"] == [
        (200, stage, [0.040, 0.040])]
    assert report.gate([before], [past, within])["screen"] == []


def test_a_stage_with_too_few_samples_is_listed_not_judged():
    before = run(level(1, count=10, **{"subagents:_admitted": 0.068}))
    after = run(level(1, count=10, **{"subagents:_admitted": 0.117}))
    found = report.gate([before], [after])
    assert found["past"] == [] and found["few"] == [(1, "subagents: admitted")]


def test_a_load_run_at_more_turns_a_second_is_listed_apart():
    before = run(level(200, sent=105, **{"model:_until_open": 0.016}))
    busier = run(level(200, sent=398, **{"model:_until_open": 0.176}))
    found = report.gate([before], [busier])
    assert found["past"] == []
    assert found["busier"] == [(200, "model: until open", 0.016, [0.176])]
    # At the same throughput, the same miss is past
    same = run(level(200, sent=110, **{"model:_until_open": 0.176}))
    assert report.gate([before], [same])["past"] == [
        (200, "model: until open", 0.016, [0.176])]


def test_the_verdict_states_its_rule_and_whether_it_is_met():
    before = run(level(10, **{"logs:_write": 0.004}))
    after = run(level(10, **{"logs:_write": 0.020}))
    lines = report.verdict_lines(report.gate([before], [after]), 1, 1)
    assert lines[0].startswith("The gate (1 before(s), 1 after(s)): the full "
                               "screen's loop at most 33.3 ms at p95")
    assert "  10  logs: write: p95 4.0 -> 20.0 ms" in lines
    assert lines[-1] == "1 stage-load(s) past the gate"


def test_the_baseline_names_the_stages_that_wait_most():
    results = {"label": "before", "started": "now", "python": "3.14",
               "gil": True, "cores": 4, "first_chunk_seconds": 0.2,
               "chunk_gap_seconds": 0.02,
               "levels": [level(1, **{"locks:_wait": 0.5, "logs:_write": 0.1,
                                      "model:_a call, whole": 9.0})]}
    text = report.markdown(results)
    assert "**1**: locks: wait (500 ms), logs: write (100 ms)" in text
    assert text.index("What a message sees") < text.index("Where it comes from")
    assert "| wait | 500 / 500 / 500 |" in text


def test_the_probes_find_every_seam_they_wrap():
    """Every method the probes wrap still exists (a renamed one stops the
    probed server at its start): installed in a process of its own, since
    they wrap ZERO's classes for good."""
    tree = Path(__file__).resolve().parents[3]
    code = (
        "import sys; sys.path.insert(0, sys.argv[1]); "
        "from dev.stress import probes; "
        "from core.llm import Draft; "
        "from server.watchers import DraftBuffer, Watcher; "
        "probes.install(); "
        "w = Watcher(draft_deltas=True); "
        "d = Draft(); d.add_content('hello'); "
        "buf = DraftBuffer(1, 1, d); buf.chunks.append('hello'); buf.total_len = 5; "
        "w.put(buf); "
        "[ev] = w.take(0.1); "
        "assert 'draft' in ev and id(ev) in probes.PUT_AT"
    )
    done = subprocess.run([sys.executable, "-c", code, str(tree)],
                          capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr


def test_report_compare_returns_verdict_and_pass_flag():
    before = run(level(10, **{"logs:_write": 0.004}))
    good = run(level(10, **{"logs:_write": 0.004}))
    bad = run(level(10, **{"logs:_write": 0.020}))
    text, passed, found = report.compare([before], [good])
    assert passed is True
    assert found["past"] == []
    assert "The gate is met" in text
    text, passed, found = report.compare([before], [bad])
    assert passed is False
    assert len(found["past"]) == 1
    assert "1 stage-load(s) past the gate" in text


def test_sweep_killed_runs_only_removes_dead_marked_run_dirs(tmp_path):
    worktrees = tmp_path / "zero-stress-worktrees"
    (worktrees / "123-slot" / "tree").mkdir(parents=True)
    runs = tmp_path / "zero-stress-runs"
    dead = runs / "run-dead"
    dead.mkdir(parents=True)
    (dead / "run.pid").write_text("99999999")
    live = runs / "run-live"
    live.mkdir(parents=True)
    (live / "run.pid").write_text(str(os.getpid()))
    orphan = runs / "run-orphan"
    (orphan / "load-1" / "home").mkdir(parents=True)
    unmarked = runs / "notes-folder"
    unmarked.mkdir(parents=True)
    (unmarked / "keep.txt").write_text("keep")
    legacy_unmarked = tmp_path / "zero-stress-custom"
    legacy_unmarked.mkdir()
    (legacy_unmarked / "keep.txt").write_text("keep")
    legacy_dead = tmp_path / "zero-stress-olddead"
    legacy_dead.mkdir()
    (legacy_dead / "run.pid").write_text("99999999")

    logged = []
    stress_run.sweep_killed_runs(logged.append, cache_dir=tmp_path)

    assert (worktrees / "123-slot" / "tree").is_dir()
    assert live.is_dir()
    assert (unmarked / "keep.txt").is_file()
    assert (legacy_unmarked / "keep.txt").is_file()
    assert not dead.exists()
    assert not orphan.exists()
    assert not legacy_dead.exists()


def test_baseline_worktree_cleans_up_and_checks_filesystem(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    for args in (
        ("init", "-q", "-b", "main"),
        ("config", "user.name", "Tester"),
        ("config", "user.email", "tester@example.invalid"),
    ):
        subprocess.run(["git", "-C", str(repo), *args], check=True)
    (repo / "a.txt").write_text("one\n")
    subprocess.run(["git", "-C", str(repo), "add", "a.txt"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"], check=True)
    commit = stress_run.git_commit(repo, "HEAD")
    wt_base = tmp_path / "worktrees"

    seen = None
    with stress_run.baseline_worktree(repo, commit, base_dir=wt_base) as tree:
        seen = tree
        assert (tree / "a.txt").read_text() == "one\n"
        assert (wt_base / "run.pid").is_file()
    assert not seen.exists()
    assert not (wt_base / "run.pid").exists()

    def fake_stat(path):
        return SimpleNamespace(st_dev=1 if Path(path) == repo else 2)

    monkeypatch.setattr(stress_run.os, "stat", fake_stat)
    with pytest.raises(RuntimeError, match="matching filesystems"):
        stress_run.assert_same_filesystem(repo, wt_base)


@pytest.mark.parametrize("different_counts", [False, True])
def test_paired_stress_enforces_a_common_workload_at_every_load(
        tmp_path, monkeypatch, different_counts):
    checkout = tmp_path / "checkout"
    relative = Path("agents/zero/src")
    old = checkout / relative / "dev/stress"
    old.mkdir(parents=True)
    baseline_runner = "# Legacy benchmark runner\n"
    (old / "run.py").write_text(baseline_runner)
    (old / "model_server.py").write_text('KINDS = ("plain", "subagent", "workflow")\n')
    repo = stress_run.repo_root()

    @contextmanager
    def baseline(repo, commit):
        assert commit == "5979b6b"
        yield checkout

    def run_paired(command, cwd, check):
        assert check
        index = command.index("--out") + 1
        out = Path(command[index])
        out.mkdir()
        if cwd == checkout / relative:
            assert "--kinds" not in command
            assert (old / "model_server.py").read_text() == "KINDS = ('subagent', 'plain')\n"
            assert (old / "run.py").read_text() == baseline_runner
        else:
            assert command[command.index("--kinds") + 1:] == ["subagent", "plain"]
        levels = []
        for load in [1, 10, 50, 100, 200]:
            counts = {"subagent": load, "plain": load}
            level = {
                "load": load, "turns_each": 2, "seconds": 1, "left_over": {},
                "server_stopped_cleanly": True,
                "checks": {"turns_planned": 2 * load, "turns_answered_right": 2 * load,
                           "turns_sent": 2 * load, "whole": True},
                "stages": {f"message: a {kind} turn, whole": summary([0.02] * count)
                           for kind, count in counts.items()},
            }
            if out.name.startswith("after"):
                level["turn_counts"] = counts
                if out.name == "after-2" and load == 50 and different_counts:
                    level["turn_counts"] = {"subagent": load - 1, "plain": load + 1}
            levels.append(level)
        (out / "results.json").write_text(json.dumps({"levels": levels}))

    monkeypatch.setattr(stress_run, "repo_root", lambda _source: repo)
    monkeypatch.setattr(stress_run, "git_commit", lambda _repo, ref: ref)
    monkeypatch.setattr(stress_run, "baseline_worktree", baseline)
    monkeypatch.setattr(stress_run.subprocess, "run", run_paired)
    args = SimpleNamespace(
        against="5979b6b", kinds=("subagent", "plain"), pairs=2, loads=list(stress_run.LOADS),
        first_chunk_seconds=0.2, chunk_gap_seconds=0.02,
    )
    assert stress_run.run_against(args, tmp_path, lambda _message: None) == int(different_counts)
    found = json.loads((tmp_path / "summary.json").read_text())
    assert found["common_kinds"] == ["subagent", "plain"]
    assert found["turn_counts"]["before-1"]["200"] == {"subagent": 200, "plain": 200}
    assert "The gate is met" in found["verdict"]
    if different_counts:
        assert "pair 2: before and after ran different workloads" in found["integrity_issues"]
    else:
        assert found["integrity_issues"] == [] and found["passed"]


def test_resolve_source_tree_handles_current_and_legacy_layouts(tmp_path):
    standalone = tmp_path / "standalone"
    marker = standalone / "dev/stress/run.py"
    marker.parent.mkdir(parents=True)
    marker.touch()
    assert stress_run.resolve_source_tree(standalone) == standalone

    modern = tmp_path / "modern"
    (modern / "agents/zero/src/dev/stress").mkdir(parents=True)
    (modern / "agents/zero/src/dev/stress/run.py").write_text("")
    assert stress_run.resolve_source_tree(modern, Path("agents/zero/src")) == (
        modern / "agents/zero/src"
    )

    legacy = tmp_path / "legacy"
    (legacy / "agents/v7/dev/stress").mkdir(parents=True)
    (legacy / "agents/v7/dev/stress/run.py").write_text("")
    assert stress_run.resolve_source_tree(legacy, Path("agents/zero/src")) == (
        legacy / "agents/v7"
    )

    with pytest.raises(RuntimeError, match="no ZERO stress tree"):
        stress_run.resolve_source_tree(tmp_path / "empty", Path("agents/zero/src"))
