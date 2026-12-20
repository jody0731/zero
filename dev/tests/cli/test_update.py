"""Update presentation, numeric release ordering and independent installations."""

import subprocess

import pytest

from apps.cli import update
from dev import release
from dev.engine_fixture import runnable
from installation import releases


def test_releases_compare_as_numbers_and_other_tags_are_ignored():
    assert release.newest(["v0.9.0", "v0.10.0", "v0.6.2.2", "nightly",
                          "v1.0-rc"]) == "v0.10.0"
    assert release.newest(["v0.6.2", "v0.6.2.2"]) == "v0.6.2.2"
    assert release.newest([]) is None


@pytest.mark.parametrize("contents", ["unversioned", "clean", "modified", "local commit"])
def test_a_development_tree_is_never_rewritten_by_install_or_update(tmp_path, contents, monkeypatch):
    from apps.cli import main

    tree = tmp_path / "tree"
    tree.mkdir()
    if contents != "unversioned":
        subprocess.run(["git", "init", "-q", str(tree)], check=True)
    (tree / "main.py").write_text(contents)
    if contents != "unversioned":
        subprocess.run(["git", "-C", str(tree), "add", "main.py"], check=True)
        subprocess.run(["git", "-C", str(tree), "-c", "user.name=Tester", "-c",
                        "user.email=tester@example.invalid", "commit", "-qm", "mine"], check=True)
        if contents == "modified":
            (tree / "main.py").write_text("changed after commit")
    before = {p: p.read_bytes() for p in tree.rglob("*") if p.is_file()}

    def forbidden(*args, **kwargs):
        pytest.fail("A source checkout started an installer, network or git command")

    monkeypatch.setattr(main, "ROOT", tree)
    monkeypatch.setattr(subprocess, "run", forbidden)
    monkeypatch.setattr(update.releases, "newest", forbidden)
    said = []
    assert main.install() == 1
    assert update.update(tree, said.append) == 1
    assert "development checkout" in said[0]
    assert before == {p: p.read_bytes() for p in tree.rglob("*") if p.is_file()}


def test_the_changelog_sections_between_two_releases():
    notes = (
        "# Changelog\n\n## 0.3.0\n\nC.\n\n## 0.2.0\n\nB.\n\n## 0.1.0\n\nA.\n"
    )
    assert releases.changes(notes, "0.1.0", "0.3.0") == (
        "## 0.3.0\n\nC.\n\n## 0.2.0\n\nB."
    )
    assert releases.changes(notes, None, "0.1.0") == "## 0.1.0\n\nA."


def test_zero_update_updates_the_folder_the_command_runs_from(paths, monkeypatch):
    from apps.cli import main as zero

    seen = []
    monkeypatch.setattr(update, "update", lambda root: seen.append(root) or 0)
    assert zero.main(["update"]) == 0
    assert seen == [zero.ROOT]
    assert (zero.ROOT / "apps" / "cli" / "main.py").exists()


def test_install_puts_the_launcher_where_it_is_told(paths, tmp_path, monkeypatch):
    from apps.cli import main as zero
    from installation import install_folder

    folder = tmp_path / "bin"
    monkeypatch.setattr(zero, "ROOT", runnable(tmp_path / "standalone") / "zero")
    assert zero.main(["install", "--bin", str(folder), "--dir", str(tmp_path / "store")]) == 0
    assert (folder / "zero").is_file()
    assert not (install_folder.default_bin() / "zero").exists()


def test_the_help_names_zero_as_the_readme_does():
    from apps.cli import main as zero

    parser, _ = zero.parser_for([])
    assert parser.description.startswith("Z.E.R.O., a general purpose agent.")
