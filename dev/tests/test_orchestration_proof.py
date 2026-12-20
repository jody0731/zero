"""Exercise the real sandbox and the three-adapter proof without external requests."""

import json
import os
import subprocess
import sys


def test_dry_proof_exercises_all_three_adapters_and_never_caches_live_success(tmp_path, proof_checkout):
    script = proof_checkout / "evals" / "orchestration_proof.py"
    work = tmp_path / "work"
    work.mkdir()
    out = tmp_path / "proof"
    result = subprocess.run(
        [sys.executable, "-B", script, "--out", out], cwd=work, capture_output=True,
        text=True, timeout=60, env={**os.environ, "HOME": str(work), "ZERO_HOME": str(work / "zero"),
                                  "XDG_CACHE_HOME": str(work / "cache")},
    )
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report["topic_usd"] == 0
    assert report["homes_unchanged"] == 4
    assert set(report["offline"]) == {"openai", "google", "deepseek"}
    for cell in report["offline"].values():
        assert cell["negative_controls"] == 4
        assert (cell["reader_calls"], cell["blind_calls"]) == (2, 1)
        assert cell["spent_usd"] == cell["leaks"] == 0
    ledger = json.loads((out / "topic.json").read_text())
    assert ledger["dry_run_negative_control_passed"] and ledger["dry_run_passed"]
    assert not ledger["cell_cache"] and not ledger["reservations"]
