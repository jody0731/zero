"""The command line routes: the full screen, `zero mcp serve` and the server are
each an entry of their own, exec'd in its place with the words as they came;
the plain commands run in its own process. No app loads another."""

import subprocess
import sys

import pytest

from apps.cli import main as zero
from apps.tui import main as tui


@pytest.fixture
def execs(monkeypatch):
    run = []
    monkeypatch.setattr("os.execv", lambda path, argv: run.append(argv))
    return run


@pytest.mark.parametrize("argv", [
    [], ["new"], ["-r"], ["--resume"], ["new", "--mode", "readOnly"], ["--model", "m"],
    ["new", "--model", "m", "--mode", "workspace"],
    # `new` after the flags, as the usage line has it
    ["--mode", "readOnly", "new"], ["--model", "m", "new"],
])
def test_the_browser_is_exec_d_with_the_words_as_they_came(execs, argv):
    zero.main(argv)
    assert execs == [[sys.executable, "-I", "-B", "-X", "utf8", str(zero.HTTP_DOOR_SCRIPT),
                      "web", *argv]]
    assert zero.TUI_SCRIPT.is_file()


def test_a_send_and_a_stray_word_are_not_the_full_screens(execs, capsys):
    assert zero.main(["list"]) == 2
    assert "unknown command 'list'" in capsys.readouterr().err
    for flag in ("-p", "--print"):
        _, args = zero.parser_for([flag, "hi"])
        assert args.command is None and args.p == "hi"
    assert execs == []


def test_the_full_screen_parses_its_own_flags():
    args = tui.parser().parse_args(
        ["new", "--mode", "readOnly", "--network", "off", "--model", "m"])
    assert (args.new, args.mode, args.network, args.model) == ("new", "readOnly", "off", "m")
    assert not args.r and tui.parser().parse_args(["--resume"]).r
    for wrong in (["old"], ["--json"], ["new", "--bogus"]):
        with pytest.raises(SystemExit):
            tui.parser().parse_args(wrong)


def test_the_command_line_loads_nothing_of_the_full_screen():
    code = ("import sys, apps.cli.main; print(sorted(m for m in sys.modules "
            "if m.startswith('apps.tui') or m.split('.')[0] == 'textual'))")
    done = subprocess.run([sys.executable, "-c", code], cwd=zero.ROOT,
                          capture_output=True, text=True, check=True)
    assert done.stdout.strip() == "[]"


def test_the_full_screen_loads_nothing_of_the_command_line():
    code = ("import sys, apps.tui.main, apps.tui.app; print(sorted(m for m in "
            "sys.modules if m.startswith(('apps.cli', 'apps.mcp'))))")
    done = subprocess.run([sys.executable, "-c", code], cwd=zero.ROOT,
                          capture_output=True, text=True, check=True)
    assert done.stdout.strip() == "[]"


def test_the_full_screens_entry_runs_as_a_script():
    # Its imports resolve from anywhere, and its words are its own
    done = subprocess.run([sys.executable, str(zero.TUI_SCRIPT), "--help"],
                          cwd="/", capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    assert "zero tui" in done.stdout and "--network {off,on}" in done.stdout


def test_the_full_screen_needs_a_terminal(monkeypatch, capsys, paths):
    # Run with no terminal, it says how scripts reach ZERO, and starts no server
    monkeypatch.setattr(tui, "ensure_server", lambda *a, **k: pytest.fail("server"))
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    assert tui.main([]) == 1
    assert "zero -p [TEXT]" in capsys.readouterr().err


def test_version_prints_this_copy_s_version_and_reaches_no_server(capsys):
    import paths
    with pytest.raises(SystemExit) as stop:
        zero.main(["--version"])
    assert stop.value.code == 0
    assert capsys.readouterr().out == f"zero {paths.changelog_version()}\n"


def test_zero_doctor_is_exec_d_as_its_own_entry(execs):
    zero.main(["doctor"])
    assert execs == [[sys.executable, "-I", "-B", "-X", "utf8", str(zero.DOCTOR_SCRIPT)]]
    assert zero.DOCTOR_SCRIPT.is_file()


def test_explicit_tui_keeps_the_terminal_entry(execs):
    zero.main(["tui", "new", "--mode", "readOnly", "--network", "on"])
    assert execs == [[sys.executable, "-I", "-B", "-X", "utf8", str(zero.TUI_SCRIPT),
                      "new", "--mode", "readOnly", "--network", "on"]]


@pytest.mark.parametrize("argv", [
    ["new", "--network", "off"],
    ["--network", "off", "new"],
    ["web", "new", "--network", "off"],
])
def test_web_network_flag_reaches_the_launch_url(execs, argv, paths, monkeypatch):
    from apps.http_door import main as door

    zero.main(argv)
    assert len(execs) == 1 and execs[0][6] == "web"
    launches = []
    monkeypatch.setattr(door, "web", lambda paths, launch: launches.append(launch) or 0)
    assert door.main(execs[0][6:]) == 0
    assert len(launches) == 1
    assert (launches[0]["view"], launches[0]["network"]) == ("new", "off")
