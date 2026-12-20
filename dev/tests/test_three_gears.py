"""Real CLI, sandbox, orchestration, MCP and provider wire paths with simulated model replies."""

import json
import os
import runpy
import subprocess
import sys


def test_three_gears_dry_rehearsal_isolated_and_unbillable(tmp_path, proof_checkout):
    script = proof_checkout / "evals/benchmarks/cross_harness_3gear.py"
    work = tmp_path / "work"
    work.mkdir()
    out = tmp_path / "proof"
    process = subprocess.run(
        [sys.executable, "-B", script, "--out", out], cwd=work, capture_output=True,
        text=True, timeout=115, env={**os.environ, "HOME": str(work), "ZERO_HOME": str(work / "zero"),
                                    "XDG_CACHE_HOME": str(work / "cache")},
    )
    assert process.returncode == 0, process.stderr
    report = json.loads(next(out.glob("report-*.json")).read_text())
    ledger = json.loads((out / "topic.json").read_text())
    assert report["negative_controls"] >= 35
    assert not report["live"] and report["api_usd"] == report["unknown_usd"] == 0
    assert ledger["dry_run_passed"] and ledger["dry_run_negative_control_passed"]
    assert not ledger["cell_cache"] and not ledger["reservations"]
    assert json.loads(next(out.glob("homes-*.json")).read_text())["unchanged_count"] == 4

    judge = runpy.run_path(str(script.parent / "gears/scenarios.py"))["JUDGE"]
    trials = report["rows"]
    assert set(trials) == {"1a", "1b", "2a", "2b", "3"}
    for scenario, trial in trials.items():
        assert trial["zero"]["commit"] == trial["agy"]["commit"]
        assert trial["zero"]["checks"]["behavior"]["passed"] is scenario.endswith("b")
        assert all(trial[arm]["effort"] == "high" for arm in ("zero", "agy"))
        assert trial["judge"]["model"] == judge
        assert trial["judge"]["effort"] == "xhigh"
        assert set(trial["judge"]["mapping"].values()) == {"agy", "zero"}
        assert trial["judge"]["tool_calls"] == 0
        assert not trial["agy"]["yes"] and not trial["zero"]["yes"]
    assert trials["2a"]["zero"]["review"]["accepted"] == "yes"
    assert trials["2b"]["zero"]["scout_count"] == 2
    for name, skill in [("2a", "build-review"), ("2b", "council")]:
        proof = trials[name]["zero"]
        assert proof["orchestration_skill"] == skill
        calls = [item["tool"] for item in proof["actions"]]
        assert calls.count("start_subagent") == 2
        assert calls.count("board") == 2
        assert "wait" in calls and "subagents" in calls
        assert proof["errors"] == 0
    assert all(not trials[name]["zero"]["children"] for name in ("1a", "1b"))
    operations = trials["3"]["zero"]["operations"]
    assert "wait" in operations
    assert [name for name in operations if name != "wait"] == [
        "board", "board", "start_agent", "agents", "message",
    ]
