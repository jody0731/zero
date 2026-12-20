"""Completion candidates come from the live argparse command tree."""

from pathlib import Path
import subprocess

import pytest

from apps.cli import main, commands, completions


@pytest.mark.parametrize("shell", completions.SHELLS)
def test_completions_cover_root_family_and_nested_verbs(shell, capsys):
    assert main.main(["completions", shell]) == 0
    text = capsys.readouterr().out
    for word in (*commands.FAMILIES, *main.OWN_COMMANDS, *main.TUI_COMMANDS,
                 "model server", "probe", "serve", "--cd", "--thinking-effort"):
        assert word in text
    assert str(Path.home()) not in text


def test_bash_completes_contextual_words_and_flags(tmp_path, capsys):
    main.main(["completions", "bash"])
    file = tmp_path / "completions.bash"
    file.write_text(capsys.readouterr().out, encoding="utf-8")
    for words, expected in [
        ("model server co", "connect"), ("mcp ser", "serve"), ("app --c", "--cd"),
        ("completions p", "powershell"), ("agen", "agent"),
        ("stat", "status"), ("status --v", "--verify"), ("status --o", "--open"),
    ]:
        result = subprocess.check_output([
            "bash", "--noprofile", "--norc", "-c",
            'source "$1"; shift; COMP_WORDS=(zero "$@"); COMP_CWORD=$#; _zero_commands; '
            'printf "%s\\n" "${COMPREPLY[@]}"', "complete", str(file), *words.split(),
        ], text=True)
        assert result.strip() == expected
