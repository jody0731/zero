"""Verify free-threaded 3.14t stays GIL-free across all shipping imports."""

from pathlib import Path
import subprocess
import sys

HERE = Path(__file__).resolve().parents[2]


def test_websockets_and_shipping_imports_keep_gil_disabled():
    """Importing websockets, readers, assembly, and server.main leaves GIL off."""
    code = (
        "import sys\n"
        "import websockets, websockets.sync.client\n"
        "import pdfplumber, pypdfium2, PIL.Image, openpyxl, tinytag\n"
        "import assembly, server.main\n"
        "gil = getattr(sys, '_is_gil_enabled', lambda: False)()\n"
        "print(websockets.__version__, gil)\n"
        "assert gil is False, 'GIL was re-enabled!'\n"
    )
    done = subprocess.run(
        [sys.executable, "-W", "error::RuntimeWarning", "-c", code],
        cwd=HERE,
        capture_output=True,
        text=True,
    )
    assert done.returncode == 0, done.stderr or done.stdout
    assert "False" in done.stdout
