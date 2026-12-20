"""Complete a nested command in the native PowerShell engine."""

import os
from pathlib import Path
import subprocess


def test_command_completion_reaches_nested_flags(tmp_path):
    env = dict(os.environ)
    env["PATH"] = env["ZERO_NATIVE_DIR"] + os.pathsep + env["PATH"]
    env["ZERO_HOME"] = str(tmp_path / "home")
    script = r"""
$ErrorActionPreference = 'Stop'
zero completions powershell | Out-String | Invoke-Expression
foreach ($line in @('zero model server co', 'zero model server --he')) {
    (TabExpansion2 $line $line.Length).CompletionMatches.CompletionText
}
"""
    assert (Path(env["ZERO_NATIVE_DIR"]) / "zero.exe").is_file()
    result = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
        env=env, cwd=tmp_path, capture_output=True, text=True, timeout=25,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == ["connect", "--help"]
