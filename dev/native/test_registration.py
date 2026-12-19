"""All native modules for this host can load without starting the product."""

import os
from pathlib import Path
import subprocess
import sys

import operating_system


def test_native_code_registers_nothing(tmp_path):
    root = Path(operating_system.__file__).parents[1]
    names = []
    for path in sorted((root / "operating_system").rglob("*.py")):
        relative = path.relative_to(root)
        if operating_system.loadable(relative):
            names.append(".".join(relative.with_suffix("").parts).removesuffix(".__init__"))
    assert f"operating_system.{operating_system.SYSTEM}.files" in names
    code = """
import importlib
import sys
for name in sys.argv[1:]:
    importlib.import_module(name)
assert not {"core", "settings", "assembly", "client", "components", "server"} & sys.modules.keys()
"""
    subprocess.run([sys.executable, "-B", "-c", code, *names], check=True, cwd=tmp_path,
                   env={**os.environ, "PYTHONPATH": str(root)})
