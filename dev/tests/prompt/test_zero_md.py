"""The harness itself knows nobody: who ZERO is and who the user is come from
the user's own files (test_instructions.py), never from the code."""

from pathlib import Path

from dev import release, release_parity

HERE = Path(__file__).resolve().parents[3]


def test_the_code_names_no_user_or_machine():
    names = release.local_names(HERE)
    found = [
        f"{path}:{n} names {name}"
        for path in sorted(release_parity.source_paths(HERE, include_development=True))
        for n, line in enumerate((HERE / path).read_text(encoding="utf-8", errors="replace").splitlines(), 1)
        if (name := release.named(line, names))
    ]
    assert found == []
