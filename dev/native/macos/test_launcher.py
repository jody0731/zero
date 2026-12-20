"""The signed launcher embeds Python in an isolated configuration."""

import os
from pathlib import Path
import subprocess


def test_a_departing_reader_gets_normal_python_pipe_handling(tmp_path):
    command = Path(os.environ["ZERO_NATIVE_DIR"]) / "zero"
    reader, writer = os.pipe()
    os.close(reader)
    try:
        result = subprocess.run([command, "--version"], stdout=writer, stderr=subprocess.PIPE,
                                cwd=tmp_path, restore_signals=True, timeout=15)
    finally:
        os.close(writer)
    # An unhandled SIGPIPE gives a negative signal number. Python reports
    # an unsuccessful flush but can still finish its normal cleanup.
    assert result.returncode > 0 and b"BrokenPipeError" in result.stderr, result
