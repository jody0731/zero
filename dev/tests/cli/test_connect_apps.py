"""Real zero launchers, isolated app settings and the five-tool discovery handshake."""

import json
import os
import subprocess
import tomllib

import pytest

from apps.cli import connect, main


@pytest.fixture
def installation(tmp_path, monkeypatch):
    home = tmp_path / "client home"
    bindir = home / "bin"
    bindir.mkdir(parents=True)
    for key in ("ZERO_LAUNCHER", "CODEX_HOME", "CLAUDE_CONFIG_DIR"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("ZERO_HOME", str(home / "untouched"))
    monkeypatch.setenv("PATH", str(bindir) + os.pathsep + os.environ["PATH"])
    from dev.engine_fixture import runnable
    assert main.install_release(runnable(tmp_path / "engine"), bindir, tmp_path / "store") == 0
    return home, bindir / "zero"


def run(launcher, *args, stdin=None):
    return subprocess.run([launcher, "connect", *args], input=stdin, capture_output=True,
                          timeout=10, text=True)


@pytest.mark.parametrize("target,file", [
    ("claude", ".claude.json"),
    ("codex", ".codex/config.toml"),
    ("antigravity", ".gemini/config/mcp_config.json"),
    ("cursor", ".cursor/mcp.json"),
])
def test_registers_and_checks_real_stdio_without_starting_service(installation, target, file):
    home, launcher = installation
    config = home / file
    config.parent.mkdir(exist_ok=True, parents=True)
    if target == "codex":
        original = '# Leave me\n[mcp_servers.keep]\ncommand = "other"\n'
    else:
        original = '{"mcpServers":{"keep":{"command":"other"}},"preference":true}'
    config.write_text(original)
    result = run(launcher, target)
    assert result.returncode == 0, result.stderr
    assert "5 tools in " in result.stdout
    before = config.stat()
    text = config.read_text()
    if target == "codex":
        assert text.startswith(original)
        settings = tomllib.loads(text)["mcp_servers"]
    else:
        assert json.loads(text)["preference"]
        settings = json.loads(text)["mcpServers"]
    assert settings == {"keep": {"command": "other"},
                        "zero": {"command": str(launcher), "args": ["mcp", "serve"]}}
    assert before.st_mode & 0o777 == 0o600
    second = run(launcher, stdin=f"{connect.TARGETS.index(target) + 1}\n")
    assert second.returncode == 0, second.stderr
    assert config.stat().st_ino == before.st_ino
    assert config.read_text() == text
    assert not (home / "untouched").exists()


def test_one_discovers_on_path_without_registering(installation, monkeypatch):
    home, launcher = installation
    before = set(home.rglob("*"))
    result = run(launcher, "one")
    assert result.returncode == 0, result.stderr
    assert f"PATH · {launcher} mcp serve · 5 tools" in result.stdout
    assert before == set(home.rglob("*"))
    monkeypatch.setenv("PATH", str(home))
    assert run(launcher, "one").returncode == 1


@pytest.mark.parametrize("bad", [
    "invalid", "[]", '{"mcpServers": null}', '{"a":1,"a":2}',
    '{"mcpServers":{"zero":{"command":"something else"}}}',
])
def test_ambiguous_or_unreadable_config_stays_intact(installation, bad):
    home, launcher = installation
    path = home / ".claude.json"
    path.write_text(bad)
    with pytest.raises(ValueError):
        connect.register(path, str(launcher))
    assert path.read_text() == bad


def test_existing_stdio_moves_to_new_absolute_command(installation):
    home, launcher = installation
    path = home / "config.toml"
    path.write_text('[mcp_servers.zero]\nargs = ["mcp", "serve"]\ncommand = "old"\n'
                    '[mcp_servers.zero.env]\nA = "ok"\n[mcp_servers.other]\ncommand = "old"\n')
    connect.register(path, str(launcher))
    saved = tomllib.loads(path.read_text())["mcp_servers"]
    assert saved["zero"]["command"] == str(launcher)
    assert saved["zero"]["env"] == {"A": "ok"}
    assert saved["other"]["command"] == "old"


def test_failure_before_any_config_write(installation, monkeypatch):
    home, launcher = installation
    launcher.write_text("#!/bin/sh\necho '{}'\necho '{}'\n")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home / "custom"))
    monkeypatch.setenv("CODEX_HOME", str(home / "other"))
    assert connect.config_path("claude") == home / "custom" / ".claude.json"
    assert connect.config_path("codex") == home / "other" / "config.toml"
    assert main.main(["connect", "claude"]) == 1
    assert not (home / "custom").exists()
