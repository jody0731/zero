"""The build: a hash of the files that ship (protocol/version.py)."""

from protocol import version


def tree(root):
    for name, text in {
        "protocol/engine.txt": "LICENSE\ncore/loop.py\nmodel/catalog.toml\nprompt/SOUL.md\nprotocol/engine.txt\n",
        "protocol/repository.txt": "docs/media/screen.png\nprotocol/repository.txt\n",
        "docs/media/screen.png": "image",
        "core/loop.py": "LOOP = 1\n", "model/catalog.toml": "[x]\n",
        "prompt/SOUL.md": "Kind.\n", "LICENSE": "MIT\n",
        "dev/tests/test_a.py": "A = 1\n", "DESIGN.md": "# Design\n",
        ".venv/lib/site.py": "SITE = 1\n", "core/__pycache__/loop.pyc": "x",
    }.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)


def test_the_build_is_the_files_that_ship(tmp_path):
    tree(tmp_path)
    assert [p.as_posix() for p in version.shipped_files(tmp_path)] == [
        "LICENSE", "core/loop.py", "docs/media/screen.png", "model/catalog.toml", "prompt/SOUL.md",
        "protocol/engine.txt", "protocol/repository.txt"]


def test_a_venv_or_dev_change_is_no_new_build_and_a_template_change_is(tmp_path):
    tree(tmp_path)
    first = version.build_hash(tmp_path)
    (tmp_path / ".venv/lib/site.py").write_text("SITE = 2\n")
    (tmp_path / "dev/tests/test_a.py").write_text("A = 2\n")
    (tmp_path / "DESIGN.md").write_text("# Changed\n")
    assert version.build_hash(tmp_path) == first
    (tmp_path / "prompt/SOUL.md").write_text("Kinder.\n")
    assert version.build_hash(tmp_path) != first
    (tmp_path / "prompt/SOUL.md").write_text("Kind.\n")
    (tmp_path / "model/catalog.toml").write_text("[y]\n")
    assert version.build_hash(tmp_path) != first


def test_the_release_ships_by_the_builds_rule():
    from dev import release
    assert release.ships is version.ships


def test_readme_images_affect_repository_parity_only(tmp_path):
    from dev.release_parity import working_files
    tree(tmp_path)
    image = tmp_path / "docs/media/screen.png"
    image.write_bytes(b"\x89PNG\r\n\x1a\nfirst")
    assert version.ships(image.relative_to(tmp_path), tmp_path)
    first = version.build_hash(tmp_path)
    shipping = working_files(tmp_path, "sha1")
    image.write_bytes(b"\x89PNG\r\n\x1a\nsecond")
    assert working_files(tmp_path, "sha1") != shipping
    assert version.build_hash(tmp_path) == first
