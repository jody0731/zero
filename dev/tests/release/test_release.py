"""The release: what ships, the checks before it goes, a commit and a tag.

Real git on throwaway repositories in the test's own folder."""

import ast
import json
import shutil
import re
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest
from packaging.requirements import Requirement

import build_release
from dev import lab, release, release_parity
from installation import install_folder, releases
from protocol.version import development_only, shipped_files

HERE = Path(__file__).resolve().parents[3]


def test_upgrade_proof_bootstraps_without_the_model_sdks():
    script = """
import runpy, sys
sys.modules.update(openai=None, httpx2=None, textual=None)
sys.argv = [sys.argv[1], "--help"]
runpy.run_path(sys.argv[0], run_name="__main__")
"""
    result = subprocess.run(
        [sys.executable, "-IB", "-c", script, HERE / "dev/installed/upgrade.py"],
        capture_output=True, text=True, timeout=20,
    )
    assert result.returncode == 0, result.stderr
    assert "--work" in result.stdout


@pytest.fixture(autouse=True)
def identity(monkeypatch, tmp_path):
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "Tester")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "tester@example.invalid")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")


def git(folder, *args):
    return subprocess.run(
        ["git", "-C", str(folder), *args], check=True, capture_output=True,
        text=True,
    ).stdout.strip()


def write(root, files):
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)


GENERATION = {
    "agent/protocol/engine.txt": "CHANGELOG.md\ncore/loop.py\nmain.py\nprotocol/engine.txt\n",
    "agent/protocol/repository.txt": "README.md\ninstall.ps1\ninstall.sh\nprotocol/repository.txt\n",
    "agent/main.py": "print('hello')\n",
    "agent/core/loop.py": "LOOP = 1\n",
    "agent/README.md": "# ZERO\n",
    "agent/CHANGELOG.md": "# Changelog\n\n## 0.1.0\n\nFirst.\n",
    "agent/install.sh": "#!/bin/sh\n@ZERO_PUBLISHER_PEM@\n",
    "agent/install.ps1": "@ZERO_PUBLISHER_MODULUS@\n",
    "agent/DESIGN.md": "how it was built\n",
    "agent/CHANGES.md": "the ledger\n",
    "agent/dev/tests/test_main.py": "def test(): pass\n",
    "agent/AGENTS.md": "development guide\n",
    "agent/.github/workflows/zero-native.yml": "native checks\n",
    "agent/core/__pycache__/loop.cpython-314.pyc": "bytes\n",
    "notes.md": "the dev repo's own notes\n",
}


@pytest.fixture
def repo(tmp_path):
    """A development repository with one generation in `agent/`."""
    root = tmp_path / "dev-repo"
    root.mkdir()
    git(root, "init", "-q", "-b", "dev")
    write(root, GENERATION)
    (root / ".gitignore").write_text("__pycache__/\n")
    git(root, "add", ".")
    git(root, "commit", "-q", "-m", "work")
    return root


def files(tree):
    return sorted(
        p.relative_to(tree).as_posix() for p in tree.rglob("*") if p.is_file()
    )


def test_release_checks_scoped_credentials_without_flagging_the_catalog_url(
        tmp_path, monkeypatch):
    from components.model import servers
    from custody import CustodyStore

    monkeypatch.setenv("ZERO_HOME", str(tmp_path))
    store = CustodyStore()
    for name, key in (("openai", "synthetic-release-key"), ("deepseek", "synthetic-other-key")):
        store.save("add", servers.credential_labels(name, servers.catalog()[name]["url"]),
                   {"api_key": key})
    assert release.secrets() == {"synthetic-release-key", "synthetic-other-key"}


def test_export_ships_the_committed_generation_less_its_dev_history(
    repo, tmp_path
):
    (repo / "agent/main.py").write_text("print('not committed')\n")
    tree = tmp_path / "tree"
    release.export(repo, "agent", tree)
    assert files(tree) == [
        "CHANGELOG.md", "README.md", "core/loop.py", "install.ps1", "install.sh", "main.py",
        "protocol/engine.txt", "protocol/repository.txt",
    ]
    assert (tree / "main.py").read_text() == "print('hello')\n"


def test_uncommitted_work_in_the_generation_is_found(repo):
    assert release.uncommitted(repo, "agent") == []
    (repo / "agent/main.py").write_text("changed\n")
    (repo / "agent/new.py").write_text("new\n")
    (repo / "notes.md").write_text("elsewhere\n")
    assert release.uncommitted(repo, "agent") == ["agent/main.py",
                                                  "agent/new.py"]


@pytest.fixture
def tree(repo, tmp_path):
    tree = tmp_path / "tree"
    release.export(repo, "agent", tree)
    return tree


def test_a_clean_tree_passes(tree):
    assert release.problems(tree, "0.1.0", names={"someone"},
                            secrets={"a-long-secret-value"}) == []


def test_a_local_name_anywhere_is_a_problem(tree):
    (tree / "core/loop.py").write_text("# made on Somebox\nLOOP = 1\n")
    found = release.problems(tree, "0.1.0", names={"somebox"})
    assert found == ["core/loop.py:1 names 'somebox'"]


def test_lab_discovery_prefers_the_primary_checkout_and_accepts_an_override(tmp_path, monkeypatch):
    monkeypatch.delenv("ZERO_LAB_DIR", raising=False)
    root = tmp_path / "zero"
    root.mkdir()
    assert lab.directory(root) is None
    primary = tmp_path / "primary"
    linked = tmp_path / "linked"
    for checkout in (primary, linked):
        (checkout / "agents/zero/scripts").mkdir(parents=True)
    with pytest.raises(RuntimeError, match="ZERO_LAB_DIR"):
        lab.directory(root)
    (primary / ".git").mkdir()
    (linked / ".git").write_text("gitdir: elsewhere")
    assert lab.directory(root) == primary / "agents/zero"
    for override in (linked, linked / "agents/zero"):
        monkeypatch.setenv("ZERO_LAB_DIR", str(override))
        assert lab.directory(root) == linked / "agents/zero"


def test_local_names_are_optional_and_checked_when_available(tmp_path, monkeypatch):
    monkeypatch.setattr(release.getpass, "getuser", lambda: "example-user")
    monkeypatch.setattr(release.socket, "gethostname", lambda: "example-host")
    monkeypatch.setenv("ZERO_LAB_DIR", str(tmp_path))
    expected = {"example-user", "example-host"}
    assert release.local_names(tmp_path / "zero") == expected
    write(tmp_path, {"scripts/local-names.txt": "other-machine\nother-place\n"})
    assert release.local_names(tmp_path / "zero") == expected | {"other-machine", "other-place"}
    assert "private-folder" in release.local_names(tmp_path / "private-folder")


def test_a_key_is_found_and_never_printed(tree):
    (tree / "main.py").write_text("KEY = 'a-long-secret-value'\n")
    (tree / "README.md").write_text("token sk-abcdefghijklmnopqrstuv\n")
    found = release.problems(tree, "0.1.0", secrets={"a-long-secret-value"})
    assert found == ["README.md:1 holds something like a key",
                     "main.py:1 holds a key"]
    assert not any("a-long-secret" in line or "sk-abc" in line for line in found)


def test_dev_history_or_caches_in_the_tree_are_problems(tree):
    write(tree, {"dev/x.py": "", "DESIGN.md": "", "core/__pycache__/a.pyc": "",
                 "evals/results/run.jsonl": ""})
    found = release.problems(tree, "0.1.0")
    assert found == [
        "DESIGN.md doesn't ship",
        "core/__pycache__/a.pyc doesn't ship",
        "dev/x.py doesn't ship",
        "evals/results/run.jsonl doesn't ship",
    ]


def test_a_release_needs_its_changelog_section(tree):
    assert release.problems(tree, "0.2.0") == [
        "CHANGELOG.md has no section '## 0.2.0'"
    ]


def test_a_release_is_its_changelog_s_newest_section(tree):
    # ZERO states its version from that section (prompt/hooks.py)
    notes = tree / "CHANGELOG.md"
    notes.write_text("# Changelog\n\n## 0.1.1\n\nNext.\n\n## 0.1.0\n\nFirst.\n")
    assert release.problems(tree, "0.1.0") == [
        "CHANGELOG.md's newest section is '## 0.1.1', not '## 0.1.0'"
    ]
    assert release.problems(tree, "0.1.1") == []


def test_versions_are_dotted_numbers():
    assert release.tag("0.6.2.2") == "v0.6.2.2"
    for wrong in ("v0.6.2.2", "0.6.2.2-rc1", "six", ""):
        with pytest.raises(release.ReleaseError):
            release.tag(wrong)


PLAN = """| 6.2.2 ✅ | **The shipping ZERO** … versions from 0 |
| 7.3.2 ✅ | **The estimate** … |
| 7.4.1 ▶ | **Skills** … |
| 7.4.2 ☐ | **MCP servers** … |
| [8.0 ✅](https://example.org/product/releases/tag/v0.8.0) | Published |
| [8.1 ✅](https://example.org/product/releases/tag/v0.8.0) | Incorrect tag |
"""


def test_a_release_is_numbered_by_its_checkpoint(tmp_path):
    # Versions from 0 (6.2.2): 0 and the checkpoint's number. M7's
    # ran on by one a release from 7.0.1 (0.7.1) to 7.3.2 (0.7.6), until
    # renumbered; the number now comes from the checkpoint's row
    plan = tmp_path / "plan.md"
    plan.write_text(PLAN)
    assert release.version_of("7.4.1", plan) == "0.7.4.1"
    assert release.version_of("7.3.2", plan) == "0.7.3.2"
    assert release.version_of("6.2.2", plan) == "0.6.2.2"
    assert release.version_of("8.0", plan) == "0.8.0"
    for wrong in ("7.9.9", "0.7.4.1", "7.4", "7.4.x", "", "8.1"):
        with pytest.raises(release.ReleaseError, match="checkpoint"):
            release.version_of(wrong, plan)


def test_both_charters_name_the_checkpoint_that_produces_the_candidate_version(lab_dir):
    plan = lab_dir / "plan"
    for topic in ("7.20-8.0.md", "7.26-8.0.md"):
        charter = (plan / "topics" / topic).read_text(encoding="utf-8")
        checkpoints = re.findall(r"agents/zero/scripts/release ([0-9.]+)", charter)
        assert checkpoints and set(checkpoints) == {"8.0"}
        assert release.version_of(checkpoints[0], plan / "plan.md") == build_release.DEFAULT_VERSION == "0.8.0"


def test_the_script_takes_a_checkpoint_not_a_version(tmp_path, capsys):
    plan = tmp_path / "plan.md"
    plan.write_text(PLAN)
    assert release.main(["0.7.4.1", "--clone", str(tmp_path / "c"), "--push",
                         "--plan", str(plan)]) == 1
    assert "no checkpoint 0.7.4.1" in capsys.readouterr().err


@pytest.fixture
def clone(tmp_path):
    """The shipping repository (a bare one standing in for GitHub) and the
    release's clone of it, made the first time as the script does."""
    origin = tmp_path / "zero.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)],
                   check=True)
    folder = tmp_path / "release" / "zero"
    release.prepare(folder, str(origin))
    return origin, folder


def test_publish_commits_the_tree_and_tags_it(tree, clone):
    origin, folder = clone
    release.publish(tree, folder, "0.1.0", "first")
    assert git(folder, "describe", "--tags") == "v0.1.0"
    assert git(folder, "log", "-1", "--format=%s") == "Z.E.R.O. 0.1.0"
    message = git(folder, "tag", "--list", "--format=%(contents:subject)", "v0.1.0")
    assert message == "Z.E.R.O. 0.1.0: first"
    assert sorted(git(folder, "ls-files").splitlines()) == files(tree)
    release.push(folder, "0.1.0")
    assert git(origin, "tag") == "v0.1.0"
    assert git(origin, "rev-parse", "main") == git(folder, "rev-parse", "HEAD")


def test_the_next_release_drops_what_left_the_generation(tree, clone):
    _, folder = clone
    release.publish(tree, folder, "0.1.0", "first")
    (tree / "core/loop.py").unlink()
    write(tree, {"CHANGELOG.md": "# Changelog\n\n## 0.2.0\n\nB.\n",
                 "core/new.py": "NEW = 1\n"})
    release.publish(tree, folder, "0.2.0", "second")
    assert sorted(git(folder, "ls-files").splitlines()) == files(tree)
    assert "core/loop.py" not in files(folder)


def test_a_release_must_be_newer_than_the_last(tree, clone):
    _, folder = clone
    release.publish(tree, folder, "0.1.0", "first")
    for version in ("0.1.0", "0.0.9"):
        with pytest.raises(release.ReleaseError, match="newer"):
            release.publish(tree, folder, version, "again")
    assert git(folder, "tag") == "v0.1.0"


@pytest.mark.parametrize("last", ["--push", "--no-tests"])
def test_a_clean_copy_cannot_release_around_the_development_checkout(
        repo, tmp_path, monkeypatch, capsys, last):
    git(repo, "config", "--local", "zero.releaseSource", str(repo))
    other = tmp_path / "checkout"
    git(tmp_path, "clone", "-q", str(repo), str(other))
    write(repo, {"agent/unshipped.py": "PENDING = True\n"})
    monkeypatch.setattr(release, "HERE", other / "agent")
    plan = tmp_path / "plan.md"
    plan.write_text("| 1.0 ▶ | first |\n")
    args = ["1.0", "--clone", str(tmp_path / "shipping"), "--plan", str(plan),
            "--title", "first", last]
    assert release.main(args) == 1
    assert "registered development checkout" in capsys.readouterr().err
    assert not (tmp_path / "shipping").exists()


def test_build_catches_a_committed_file_omitted_by_git_archive(
        repo, tmp_path, monkeypatch, capsys):
    git(repo, "config", "--local", "zero.releaseSource", str(repo))
    (repo / ".git/info/attributes").write_text("main.py export-ignore\n")
    monkeypatch.setattr(release, "HERE", repo / "agent")
    plan = tmp_path / "plan.md"
    plan.write_text("| 1.0 ▶ | first |\n")
    assert release.main(["1.0", "--clone", str(tmp_path / "shipping"),
                         "--plan", str(plan), "--title", "first",
                         "--no-tests"]) == 1
    assert "missing: main.py" in capsys.readouterr().err
    assert not (tmp_path / "shipping").exists()


def package_engine(app, engine, folder):
    # Small portable containers carry the real tree at each native path,
    # including the nested NSIS payload. No installer is executed.
    if app.suffix == ".deb":
        shutil.copytree(engine, folder / "opt/ZERO/resources/engine")
        write(folder, {"DEBIAN/control": "Package: zero\nVersion: 1\nArchitecture: all\n"
                                         "Maintainer: Test\nDescription: Fixture\n"})
        subprocess.run(["dpkg-deb", "--build", folder, app], check=True, capture_output=True)
        return
    resources = "resources/engine" if app.suffix != ".dmg" else "Volume/ZERO.app/Contents/Resources/engine"
    shutil.copytree(engine, folder / resources)

    def pack(name, member):
        subprocess.run(["7z", "a", "-t7z", "-mx=0", str(name), member],
                       cwd=folder, check=True, capture_output=True)

    if app.suffix == ".exe":
        payload = "$PLUGINSDIR/app-64.7z"
        (folder / "$PLUGINSDIR").mkdir()
        pack(payload, resources)
        pack(app, payload)
    else:
        pack(app, resources)


def candidates(tree, folder, tmp_path, monkeypatch, change):
    from cryptography.hazmat.primitives.asymmetric import rsa

    version = "0.1.0"
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    publisher = tmp_path / "trusted.pem"
    publisher.write_text(build_release.pem(key))
    assets = release.archive_folder(folder, version)
    monkeypatch.setattr(build_release, "ROOT", folder)
    for target, options in build_release.TARGETS.items():
        monkeypatch.setattr(build_release, "MACHINE", target)
        dest = assets / ("zero-" + target)
        dest.mkdir(parents=True)
        engine = tmp_path / target
        shutil.copytree(tree, engine / "zero")
        command, runtime = (("bin/zero.exe", "python/python.exe") if target == "x86_64-windows"
                            else ("bin/zero", "python/bin/python3"))
        write(engine, {command: "launcher", runtime: "runtime"})
        if target == "x86_64-linux" and change != "missing status reader":
            write(engine, {"bin/status": "command status reader"})
        info = {"version": version, "machine": target, "python": build_release.PYTHON + "t",
                "source": build_release.SOURCE, "public_key": build_release.pem(key),
                "formats": build_release.home_formats(), "protocol": build_release.version.PROTOCOL,
                "oldest": build_release.version.OLDEST, "features": list(build_release.version.REQUIRED_FEATURES),
                "tracks": install_folder.TRACKS,
                "payload": install_folder.content_hash(engine), "shell_revision": build_release.shell_revision(folder)}
        if change == "missing formats":
            del info["formats"]
        if change == "runtime digest":
            write(engine, {runtime: "stale Python"})
        write(engine, {"release.json": json.dumps(info)})
        archive = dest / releases.archive_name(version, target)
        with tarfile.open(archive, "w:gz") as tar:
            tar.add(engine, arcname="zero-0.1.0")
            if change == "signed bad root":
                tar.add(engine / command, arcname="other/zero")
        stem = f"zero-{version}-{target}."
        desktop = [dest / (stem + suffix) for suffix in options["desktop"]]
        if change == "stale embedded engine":
            write(engine, {runtime: "stale Python inside the signed shell"})
        for app in desktop:
            package_engine(app, engine, tmp_path / ("staging-" + app.suffix))
        metadata = dest / (stem + "json")
        metadata.write_text(json.dumps({
            "engine": info, "desktop": "0.2.0" if change == "wrong generation" else version,
            "shell_revision": "stale" if change == "stale shell" else info["shell_revision"],
            "packages": {} if change == "updater hashes" else build_release.desktop_files(desktop),
            "repository": "stale" if change == "stale package input" else build_release.repository_hash(folder),
            "notes": (folder / "CHANGELOG.md").read_text(),
        }))
        if change == "signed installer":
            with monkeypatch.context() as altered:
                altered.setattr(build_release, "installer", lambda *args: b"different")
                build_release.seal(dest, key, [archive, metadata, *desktop], version)
        else:
            build_release.seal(dest, key, [archive, metadata, *desktop], version)
        name = releases.manifest_name(version, target)
        if change == "checksum":
            Path(f"{archive}.sha256").write_text(f"{'0' * 64}  {archive.name}\n")
        if change == "key":
            publisher = dest / (name + ".pem")
        if change == "wrong key":
            publisher.write_text(build_release.pem(build_release.publisher(tmp_path)))
        if change == "signature":
            (dest / (name + ".sig")).write_bytes(b"wrong")
        if change == "missing dmg" and target == "aarch64-macos":
            desktop[0].unlink()
        if change == "changed exe" and target == "x86_64-windows":
            desktop[0].write_bytes(b"changed")
    return publisher


@pytest.mark.parametrize("change", [
    "none", "late privacy match", "working", "ignored", "source advanced", "archive missing",
    "archive extra", "archive content", "archive mode", "checksum", "tag", "installer", "missing status reader",
    "signed installer", "key", "wrong key", "signature", "missing dmg", "changed exe",
    "stale embedded engine", "missing formats", "signed bad root", "runtime digest", "wrong generation", "stale package input", "stale shell", "updater hashes",
])
def test_push_compares_the_current_source_tag_and_archive_before_network(
        repo, tree, clone, tmp_path, monkeypatch, capsys, change):
    _, folder = clone
    git(repo, "config", "--local", "zero.releaseSource", str(repo))
    monkeypatch.setattr(release, "HERE", repo / "agent")
    release.publish(tree, folder, "0.1.0", "first")
    plan = tmp_path / "plan.md"
    plan.write_text("| 1.0 ▶ | first |\n")
    for addition in ("README.md", "install.ps1", "install.sh", "protocol/repository.txt"):
        (tree / addition).unlink()
    if change == "archive missing":
        (tree / "main.py").unlink()
    if change == "archive extra":
        write(tree, {"extra.py": "extra"})
    if change == "archive content":
        write(tree, {"main.py": "different"})
    if change == "archive mode":
        (tree / "main.py").chmod(0o755)
    publisher = candidates(tree, folder, tmp_path, monkeypatch, change)
    if change == "working":
        write(repo, {"agent/pending.py": "pending"})
    if change == "ignored":
        (repo / ".git/info/exclude").write_text("ignored.py\n")
        write(repo, {"agent/ignored.py": "pending"})
    if change == "late privacy match":
        monkeypatch.setattr(release, "local_names", lambda _: {"hello"})
    if change == "source advanced":
        write(repo, {"agent/main.py": "new"})
        git(repo, "commit", "-qam", "new source")
    if change == "tag":
        write(folder, {"extra.py": "new"})
        git(folder, "add", "extra.py")
        git(folder, "commit", "-qm", "new shipping head")
    if change == "installer":
        write(folder, {"install.sh": "different"})
    sent = []
    monkeypatch.setattr(release, "push", lambda *args: sent.append("push"))
    def inspect_assets(folder, version, files):
        assert len(files) == len(set(p.name for p in files))
        assert all(p.is_absolute() and p.exists() for p in files)
        assert {".deb", ".AppImage", ".dmg", ".exe", ".sh", ".ps1"} <= {p.suffix for p in files}
        assert sum(p.name.endswith(".tar.gz") for p in files) == 3
        return "published"

    monkeypatch.setattr(release, "github_release", inspect_assets)
    result = release.main(["1.0", "--clone", str(folder), "--plan", str(plan),
                           "--publisher", str(publisher), "--push"])
    assert result == (0 if change == "none" else 1), capsys.readouterr()
    assert sent == (["push"] if change == "none" else [])


def test_archive_folder_includes_product_name(tmp_path):
    clone = tmp_path / "release" / "zero"
    assert release.archive_folder(clone, "0.7.10.5") == (
        tmp_path / "release" / "archives" / "zero" / "0.7.10.5"
    )


def test_the_commit_carries_no_trailer(tree, clone):
    _, folder = clone
    release.publish(tree, folder, "0.1.0", "first")
    assert git(folder, "log", "-1", "--format=%B") == "Z.E.R.O. 0.1.0"


def test_a_releases_notes_are_its_changelog_section():
    changelog = (
        "# Changelog\n\nIntro.\n\n## 0.2.0\n\nSecond.\n\n- a\n\n"
        "## 0.1.0\n\nFirst.\n"
    )
    assert release.notes(changelog, "0.2.0") == "Second.\n\n- a"
    assert release.notes(changelog, "0.1.0") == "First."
    with pytest.raises(release.ReleaseError, match="no section"):
        release.notes(changelog, "0.1")


# This generation's own shipping files


def shipping():
    for relative in sorted(release_parity.source_paths(HERE)):
        if relative.suffix == ".py":
            yield HERE / relative


def test_this_generation_ships_its_readme_changelog_and_installer():
    for name in ("README.md", "CHANGELOG.md", "requirements.txt", "install.sh",
                 ".gitignore", "LICENSE"):
        assert (HERE / name).is_file(), name
    assert (HERE / "install.sh").stat().st_mode & 0o111
    assert re.search(r"^## \d+(\.\d+)+", (HERE / "CHANGELOG.md").read_text(),
                     re.MULTILINE)


def test_the_installer_is_valid_shell():
    subprocess.run(["sh", "-n", str(HERE / "install.sh")], check=True)


def test_every_package_the_shipping_code_imports_is_required():
    own = {p.name.removesuffix(".py") for p in HERE.iterdir()}
    imported = set()
    for path in shipping():
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Import):
                imported |= {a.name.split(".")[0] for a in node.names}
            elif isinstance(node, ast.ImportFrom) and node.level == 0:
                imported.add(node.module.split(".")[0])
    third = imported - own - set(sys.stdlib_module_names)
    lines = (HERE / "requirements.txt").read_text().splitlines()
    pinned = {}
    for line in lines:
        if line and not line.startswith("#"):
            package = Requirement(line)
            assert package.name not in pinned
            spec, = package.specifier
            assert spec.operator == "==" and "*" not in spec.version
            pinned[package.name] = package
    names = {
        "bs4": "beautifulsoup4", "yaml": "PyYAML", "PIL": "Pillow",
        "ApplicationServices": "pyobjc-framework-ApplicationServices",
        "AppKit": "pyobjc-framework-Cocoa", "Foundation": "pyobjc-framework-Cocoa",
        "Quartz": "pyobjc-framework-Quartz", "ScreenCaptureKit": "pyobjc-framework-ScreenCaptureKit",
    }
    # zoneinfo loads its Windows-only IANA data via importlib.resources.
    assert {names.get(m, m) for m in third} | {"tzdata"} == set(pinned)
    for host in ("linux", "darwin", "win32"):
        for name, package in pinned.items():
            installed = package.marker is None or package.marker.evaluate({"sys_platform": host})
            if name.startswith("pyobjc-"):
                assert installed == (host == "darwin")
            elif name == "tzdata":
                assert installed == (host == "win32")
            elif name == "psutil":
                assert installed == (host != "linux")
            else:
                assert installed, (name, host)


def test_shipping_code_compiles_on_the_bundled_python():
    assert "command -v python" not in (HERE / "install.sh").read_text()
    assert sys.version_info[:2] == tuple(map(int, build_release.PYTHON.split(".")[:2]))
    for path in shipping():
        compile(path.read_bytes(), str(path), "exec")


@pytest.mark.parametrize("encoding", ["utf-8", "utf-16-le", "utf-16-be"])
def test_release_and_snapshot_share_path_and_blob_scan(tree, encoding):
    key = "ghp_" + "X" * 35
    (tree / "main.py").write_bytes(b"!" + key.encode(encoding))
    (tree / (key + ".txt")).write_bytes(b"safe")
    found = release.problems(tree, "0.1.0")
    assert sorted(found) == ["File path holds something like a key", "main.py:1 holds something like a key"]
    assert key not in repr(found)


def test_manifests_exhaust_the_tracked_source_and_refuse_even_a_known_extension(repo):
    from dev.release_parity import source_files, ReleaseError

    expected = {p.as_posix() for p in shipped_files(HERE)}
    tracked = set(git(HERE, "ls-files").splitlines())
    assert ".github/workflows/release.yml" in tracked
    assert {"AGENTS.md", "dev/test-native", ".github/workflows/zero-native.yml"} <= tracked - expected
    actual = {name for name in tracked if not development_only(name)}
    assert actual == expected
    write(repo, {"agent/core/extra.py": "unexpected\n"})
    git(repo, "add", "agent/core/extra.py")
    git(repo, "commit", "-qm", "unknown")
    with pytest.raises(ReleaseError, match="extra.py"):
        source_files(repo, "agent", "sha1")


@pytest.mark.parametrize("name", ["AGENTS.md", ".github/workflows/zero-native.yml", "dev/test-native"])
@pytest.mark.parametrize("manifest", ["engine", "repository"])
def test_neither_manifest_can_admit_development_files(tree, name, manifest):
    inventory = tree / f"protocol/{manifest}.txt"
    inventory.write_text("\n".join(sorted([*inventory.read_text().splitlines(), name])) + "\n")
    with pytest.raises(ValueError, match="Bad path"):
        shipped_files(tree)


def test_standalone_export_and_tag_match_the_registered_source(tmp_path, clone):
    root = tmp_path / "zero"
    root.mkdir()
    git(root, "init", "-q", "-b", "dev")
    git(root, "config", "zero.releaseSource", str(root))
    write(root, {k.removeprefix("agent/"): v for k, v in GENERATION.items() if k.startswith("agent/")})
    workflow = ".github/workflows/release.yml"
    inventory = root / "protocol/repository.txt"
    inventory.write_text(workflow + "\n" + inventory.read_text())
    write(root, {workflow: "release job", ".gitignore": (HERE / ".gitignore").read_text()})
    inventory.write_text(inventory.read_text().replace("README.md", ".gitignore\nREADME.md"))
    git(root, "add", ".")
    git(root, "commit", "-qm", "standalone")
    for folder in (".venv", ".python", ".pytest_cache", "node_modules", "__pycache__"):
        write(root, {f"{folder}/file": "untracked"})
    expected, algorithm = release.development_source(root, ".")
    assert expected.keys() == {path.as_posix() for path in shipped_files(root)}
    assert workflow in expected
    for name in ("AGENTS.md", ".github/workflows/zero-native.yml", "dev/tests/test_main.py"):
        assert name not in expected
    export = tmp_path / "export"
    release.check_export(root, ".", export, "0.1.0", expected, algorithm)
    assert set(files(export)) == expected.keys()
    _, shipping = clone
    release.publish(export, shipping, "0.1.0", "standalone")
    assert git(shipping, "symbolic-ref", "HEAD") == "refs/heads/main"
    assert release_parity.committed_files(shipping, "v0.1.0") == expected
    write(root, {".github/workflows/unknown.yml": "unexpected"})
    with pytest.raises(release.ReleaseError, match="unknown.yml"):
        release_parity.working_files(root, algorithm)
    git(root, "switch", "-c", "main")
    with pytest.raises(release.ReleaseError, match="on dev"):
        release.development_source(root, ".")


def test_desktop_uses_the_active_changelog_version():
    import json
    from protocol.version import release

    desktop = HERE / "apps" / "desktop"
    package, lock = [json.loads((desktop / name).read_text(encoding="utf-8"))
                     for name in ("package.json", "package-lock.json")]
    assert package["version"] == lock["version"] == lock["packages"][""]["version"] == release()
