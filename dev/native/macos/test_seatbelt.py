"""Real Darwin profile admission, file confinement and command network selection."""

from pathlib import Path
import sys

import operating_system
from operating_system.macos.sandbox import canonical
from dev.native.sandbox_cases import exercise_files, exercise_network, exercise_stdio


def test_macos_profile_and_standard_io(tmp_path):
    native = operating_system.probe()
    assert native.shell == "bash" and native.os_name.startswith("macOS")
    assert native.sandbox.blocks_network, native.sandbox
    assert str(canonical("/tmp")).startswith("/private/")
    assert str(canonical("/var")).startswith("/private/")
    exercise_stdio(tmp_path)


def test_seatbelt_paths(tmp_path):
    exercise_files(tmp_path)


def test_seatbelt_network(tmp_path):
    exercise_network(tmp_path)


def test_nested_sandbox_fails_before_a_command(tmp_path):
    from components.sandbox.sandbox import Sandbox
    src = Path(operating_system.__file__).parents[1]
    code = f"""
import sys
sys.path.insert(0, {str(src)!r})
from operating_system import probe
caps = probe().sandbox
assert not caps.modes and caps.problem, caps
print(caps.problem)
"""
    result = Sandbox(tmp_path, allow_network=True).run(
        [sys.executable, "-I", "-c", code], timeout=10, text=True,
    )
    assert result.returncode == 0 and result.stdout.strip(), result.stderr


def test_keychain_uses_the_installed_launcher_and_backend(tmp_path, monkeypatch):
    import subprocess
    from dev.native.test_command import command
    from operating_system.keyring import Keyring, desktop_backend

    assert type(desktop_backend()).__module__ == "keyring.backends.macOS"
    launcher, = command()
    monkeypatch.setattr(sys, "_zero_launcher", launcher, raising=False)
    ring = Keyring(tmp_path / "test", "test")

    def intercept(argv, **kwargs):
        assert argv == [launcher, "--keyring-entry", "set", "test", ring.account]
        assert kwargs["input"] == "synthetic"
        return subprocess.CompletedProcess(argv, 0, "")

    monkeypatch.setattr(subprocess, "run", intercept)
    ring.set("synthetic")
