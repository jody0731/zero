"""Mode and network from the plain commands through the running server."""

import json
import tomllib
from itertools import product

from apps.cli import main as zero
from client.connection import Connection
from helpers import in_process_server

MODES = ("readOnly", "workspace", "full")
NETWORKS = ("off", "on")


def test_cli_starts_switches_and_reads_permissions(paths, capsys, monkeypatch):
    connection = Connection(paths)
    with in_process_server(paths, [{"content": "Answered."}], monkeypatch):
        for mode, network in product(MODES, NETWORKS):
            assert zero.main(["session", "start", "Idle", "--mode", mode,
                              "--network", network, "--json"], systemd=False) == 0
            session = json.loads(capsys.readouterr().out)["session"]
            runs = connection.runs_with(session)
            assert (runs["mode"], runs["network"]) == (mode, network)

        assert zero.main(["session", "set", session, "--network", "off"], systemd=False) == 0
        assert "network off" in capsys.readouterr().out
        assert zero.main(["session", "list"], systemd=False) == 0
        listing = capsys.readouterr().out
        assert any(line.startswith(f"{session}  idle  full  off  ")
                   for line in listing.splitlines())
        assert zero.main(["session", "read", session], systemd=False) == 0
        assert capsys.readouterr().out.startswith(f"{session}  idle  full  off  ")


def test_cli_switches_defaults_and_accepts_explicit_overrides(paths, capsys, monkeypatch):
    config = paths.home / "config.toml"
    config.write_text('mode = "workspace"\nnetwork = "off"\nmodel = "scripted"\n'
                      'custom = "keep"\njudge_model = "retired"\n')
    original = config.read_bytes()
    connection = Connection(paths)
    with in_process_server(paths, [{"content": "Answered."}], monkeypatch):
        assert zero.main(["setting", "list"], systemd=False) == 0
        listed = capsys.readouterr().out
        assert 'mode = "workspace"' in listed and 'network = "off"' in listed
        assert zero.main(["setting", "list", "--json"], systemd=False) == 0
        assert "mode_choice_required" not in json.loads(capsys.readouterr().out)
        assert connection.sessions() == []

        for argv, mode, network in (
            (["-p", "Question"], "workspace", "off"),
            (["session", "send", "Question"], "readOnly", "on"),
            (["session", "start"], "full", "on"),
        ):
            assert zero.main([*argv, "--mode", mode, "--network", network, "--json"],
                             systemd=False) == 0
            reply = json.loads(capsys.readouterr().out)
            if argv[-1] == "Question":
                assert reply["answer"] == "Answered."
            runs = connection.runs_with(reply["session"])
            assert (runs["mode"], runs["network"]) == (mode, network)
        assert config.read_bytes() == original

        assert zero.main(["setting", "set", "mode", "workspace"], systemd=False) == 0
        assert 'mode = "workspace"' in capsys.readouterr().out
        hello = connection.hello()
        assert hello["mode"] == "workspace" and "mode_choice_required" not in hello
        saved = tomllib.loads(config.read_text())
        assert saved.get("mode", "workspace") == "workspace"
        assert (saved["network"], saved["model"], saved["custom"]) == (
            "off", "scripted", "keep")
        assert "judge_model" not in saved
        assert zero.main(["session", "start", "--network", "on"], systemd=False) == 0
        runs = connection.runs_with(capsys.readouterr().out.strip())
        assert (runs["mode"], runs["network"]) == ("workspace", "on")
