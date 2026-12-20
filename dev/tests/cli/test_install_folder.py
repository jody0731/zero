"""Check signed downloads, engine registration, independent ownership and live leases."""

import hashlib
import json
import os
import socket
import subprocess
import sys
import tarfile
import time
from pathlib import Path

import pytest

from protocol import PROTOCOL
from installation import install_folder, releases
from apps.cli import update
from apps.cli import main as zero
from installation.install_folder import Busy, InstallError, InstallFolder
from installation.web_host import WebHost
from dev.releases_stand_in import StandIn
from dev.engine_fixture import KEY, PUBLIC_KEY, build, describe, runnable
from dev.installed.proof import Profile, eventually
import paths as paths_module

HERE = Path(__file__).resolve().parents[3]


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    """A home of the test's own, no mirror and no XDG folder of the user's;
    git with no user config."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    monkeypatch.delenv(releases.MIRROR_ENV, raising=False)
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "Tester")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "tester@example.invalid")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    (tmp_path / "home").mkdir()


def script(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n" + text)
    path.chmod(0o755)


def fake_release(folder, version, gil="False", source="", says=None):
    """A release folder as an archive holds one: its command answers
    --version (and notes any other call in $HOME/calls), its Python says
    whether the GIL is on."""
    top = Path(folder) / f"zero-{version}"
    said = says or f"zero {version}"
    script(top / "bin" / "zero",
           f'if [ "$1" = --version ]; then echo "{said}"; exit 0; fi\n'
           'echo "$0 $*" >> "$HOME/calls"\n')
    script(top / "python" / "bin" / "python3", f'echo "gil {gil}"\n')
    code = top / "zero"
    code.mkdir()
    (code / "CHANGELOG.md").write_text(
        f"# Changelog\n\n## {version}\n\nRelease {version}.\n")
    describe(top, version, source)
    return top


def publish(folder, version, **kwargs):
    """A release as GitHub serves it: its archive and sha256 under
    <folder>/v<version>/."""
    into = Path(folder) / f"v{version}"
    into.mkdir(parents=True)
    built = fake_release(into / "build", version, **kwargs)
    name = releases.archive_name(version)
    with tarfile.open(into / name, "w:gz") as tar:
        tar.add(built, arcname=built.name)
    seal(into, built, into / name, version)
    return into / name


def seal(into, engine, archive, version):
    metadata = into / f"zero-{version}-{releases.machine()}.json"
    metadata.write_text(json.dumps({"engine": install_folder.release_file(engine),
                                    "desktop": version,
                                    "notes": (engine / "zero/CHANGELOG.md").read_text(encoding="utf-8")}),
                        encoding="utf-8")
    build.seal(into, KEY, [archive, metadata], version)


def command_profile(tmp_path, mirror, *, source=None):
    profile = Profile(tmp_path / "command", mirror.url)
    current = runnable(tmp_path / "old", "0.7.5.3")
    describe(current, "0.7.5.3", source or mirror.url)
    profile.run(current / "bin/zero", "install")
    if source is None:
        profile.env.pop(releases.MIRROR_ENV)
    return profile


def publish_runnable(folder, mirror, version="0.7.5.4"):
    into = folder / f"v{version}"
    into.mkdir(parents=True)
    engine = runnable(into / "build", version)
    (engine / "zero/CHANGELOG.md").write_text(f"## {version}\n\nRelease {version}.\n", encoding="utf-8")
    describe(engine, version, mirror.url)
    archive = build.archive(engine, into, version)
    seal(into, engine, archive, version)
    return archive


@pytest.fixture
def published(tmp_path):
    """(folder, stand_in): the stand-in serving the releases published in
    `folder`."""
    folder = tmp_path / "published"
    folder.mkdir()
    with StandIn(folder) as stand_in:
        yield folder, stand_in


def installed(tmp_path, version, source):
    """An install folder with `version` current, as install.sh leaves it."""
    target = InstallFolder(tmp_path / "home" / ".local" / "share" / "zero")
    built = fake_release(target.scratch(), version, source=source)
    target.place(built, version)
    target.switch(version)
    target.sweep()
    return target


# Releases


def test_the_newest_release_is_where_releases_latest_leads(published):
    folder, stand_in = published
    publish(folder, "0.7.5.3")
    publish(folder, "0.7.10.1")
    assert releases.newest(stand_in.url) == "0.7.10.1"


def test_an_archive_is_fetched_whole_with_its_sum_checked(published, tmp_path):
    folder, stand_in = published
    publish(folder, "0.7.5.3")
    said = []
    path = releases.fetch(stand_in.url, "0.7.5.3", tmp_path / "in", said.append, key=PUBLIC_KEY)
    assert path.name == releases.archive_name("0.7.5.3")
    assert hashlib.sha256(path.read_bytes()).hexdigest() in (
        folder / "v0.7.5.3" / f"{path.name}.sha256").read_text()
    assert said and said[0].startswith(f"Fetching {path.name}")


def test_a_sum_that_differs_keeps_nothing_but_the_part(published, tmp_path):
    folder, stand_in = published
    archive = publish(folder, "0.7.5.3")
    Path(f"{archive}.sha256").write_text("0" * 64 + "  x\n")
    with pytest.raises(releases.ReleaseError, match="sha256"):
        releases.fetch(stand_in.url, "0.7.5.3", tmp_path / "in", key=PUBLIC_KEY)
    assert [p.suffix for p in (tmp_path / "in").iterdir()] == [".part"]


def test_a_download_cut_short_is_refused(tmp_path):
    folder = tmp_path / "published"
    publish(folder, "0.7.5.3")
    with StandIn(folder, cut_at=100) as stand_in:
        with pytest.raises(releases.ReleaseError):
            releases.fetch(stand_in.url, "0.7.5.3", tmp_path / "in", key=PUBLIC_KEY)
    assert not (tmp_path / "in" / releases.archive_name("0.7.5.3")).exists()


def test_a_release_with_no_archive_for_this_machine_says_so(published, tmp_path):
    folder, stand_in = published
    publish(folder, "0.7.5.3")
    with pytest.raises(releases.NoArchive, match="no archive for this machine"):
        releases.fetch(stand_in.url, "0.7.5.3", tmp_path / "in",
                       machine_name="riscv64-linux", key=PUBLIC_KEY)


def test_a_github_remote_names_its_releases_and_a_mirror_wins(monkeypatch):
    for remote in ("git@github.com:someone/zero.git",
                   "https://github.com/someone/zero",
                   "ssh://git@github.com/someone/zero.git"):
        assert releases.source_from_origin(remote) == (
            "https://github.com/someone/zero")
    assert releases.source_from_origin("/srv/git/zero.git") is None
    assert releases.source("https://github.com/someone/zero/") == (
        "https://github.com/someone/zero")
    monkeypatch.setenv(releases.MIRROR_ENV, "http://mirror.example/zero/")
    assert releases.source("https://github.com/someone/zero") == (
        "http://mirror.example/zero")


# The install folder


def test_a_switch_tries_places_and_keeps_the_one_before(tmp_path):
    target = installed(tmp_path, "0.7.5.3", "")
    for version in ("0.7.5.4", "0.7.5.5"):
        built = fake_release(target.scratch(), version)
        target.add(built, version, out=lambda text: None)
    assert target.current_version() == "0.7.5.5"
    assert target.state()["current"] == "versions/0.7.5.5"
    assert target.current.is_file() and not target.current.is_symlink()
    # The one before stays until the next switch; the one before it is gone
    assert sorted(p.name for p in target.versions.iterdir()) == [
        "0.7.5.4", "0.7.5.5"]
    assert list(target.incoming.iterdir()) == []


@pytest.mark.parametrize("problem", ["gil", "version"])
def test_a_release_that_does_not_run_is_never_switched_to(tmp_path, problem):
    target = installed(tmp_path, "0.7.5.3", "")
    built = fake_release(
        target.scratch(), "0.7.5.4", gil="True" if problem == "gil" else "False",
        says="zero 0.7.5.2" if problem == "version" else None)
    with pytest.raises(InstallError, match="didn't run here"):
        target.add(built, "0.7.5.4")
    assert target.current_version() == "0.7.5.3"
    assert [p.name for p in target.versions.iterdir()] == ["0.7.5.3"]


def test_a_second_switch_waits_for_no_one(tmp_path):
    target = InstallFolder(tmp_path / "install")
    with target.locked():
        with pytest.raises(Busy, match="another zero"):
            with InstallFolder(tmp_path / "install").locked():
                pass


def test_what_a_process_runs_from_is_kept(tmp_path):
    target = installed(tmp_path, "0.7.5.3", "")
    for version in ("0.7.5.4", "0.7.5.5"):
        target.place(fake_release(target.scratch(), version), version)
        state = target.state()
        state["verified"][version] = install_folder.digest(target.release(version) / "release.json")
        target.commit("0.7.5.3", state)
    # A server of 0.7.5.4's, still running: a path of its among its arguments
    busy = target.release("0.7.5.4") / "zero" / "server.py"
    busy.write_text("")
    process = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)", str(busy)])
    try:
        time.sleep(0.2)
        assert install_folder.running_from(target.release("0.7.5.4")) == [
            process.pid]
        assert install_folder.running_from(target.release("0.7.5.5")) == []
        target.tidy({"0.7.5.3"})
        assert sorted(p.name for p in target.versions.iterdir()) == [
            "0.7.5.3", "0.7.5.4"]
    finally:
        process.kill()
        process.wait()


def test_with_no_proc_every_folder_counts_as_in_use(tmp_path):
    assert install_folder.running_from(tmp_path, proc=tmp_path / "none") is None


def test_a_killed_switchs_leftovers_are_swept_but_not_the_running_one(tmp_path):
    target = InstallFolder(tmp_path / "install")
    left = target.scratch()
    (left / "zero-0.7.5.3.tar.gz.part").write_text("half")
    running = target.scratch()
    (running / "zero-0.7.5.3" / "zero").mkdir(parents=True)
    target.sweep(keep=running / "zero-0.7.5.3" / "zero")
    assert [p for p in target.incoming.iterdir()] == [running]


def clone_of(tmp_path, extra=None):
    """A clone as install.sh left one: its .venv and caches ignored."""
    origin = tmp_path / "origin"
    (origin / "apps" / "cli").mkdir(parents=True)
    (origin / "apps" / "cli" / "main.py").write_text("")
    (origin / ".gitignore").write_text(".venv/\n__pycache__/\n")
    subprocess.run(["git", "-C", str(origin), "init", "-q", "-b", "main"],
                   check=True)
    subprocess.run(["git", "-C", str(origin), "add", "."], check=True)
    subprocess.run(["git", "-C", str(origin), "commit", "-q", "-m", "ZERO"],
                   check=True)
    clone = tmp_path / "Applications" / "zero"
    subprocess.run(["git", "clone", "-q", str(origin), str(clone)], check=True)
    (clone / ".venv" / "bin").mkdir(parents=True)
    (clone / "apps" / "cli" / "__pycache__").mkdir()
    # An older release's folder, its sources gone, its caches left
    (clone / "host" / "__pycache__").mkdir(parents=True)
    (clone / "host" / "__pycache__" / "service.cpython-314.pyc").write_bytes(b"")
    for name, text in (extra or {}).items():
        (clone / name).write_text(text)
    return clone


@pytest.mark.parametrize("notes", [{}, {"notes.txt": "mine\n"}])
def test_generations_never_collect_a_source_checkout(tmp_path, notes):
    clone = clone_of(tmp_path, notes)
    before = {p: p.read_bytes() for p in clone.rglob("*") if p.is_file()}
    target = installed(tmp_path, "0.7.5.3", "")
    target.add(fake_release(target.scratch(), "0.7.5.4"), "0.7.5.4")
    assert {p: p.read_bytes() for p in clone.rglob("*") if p.is_file()} == before


def signed_command(target, directory):
    version = target.current_version()
    target.register(target.release(version), "cli", bin_folder=directory)
    return Path(target.state()["command"])


def test_a_mirror_cannot_replace_an_archive_and_its_checksum(published, tmp_path):
    folder, stand_in = published
    archive = publish(folder, "0.8.0")
    archive.write_bytes(b"forged")
    Path(str(archive) + ".sha256").write_text(f"{install_folder.digest(archive)}  {archive.name}\n")
    with pytest.raises(releases.ReleaseError, match="signed release manifest"):
        releases.fetch(stand_in.url, "0.8.0", tmp_path / "download", key=PUBLIC_KEY)
    attempt = run_install_sh(stand_in, tmp_path)
    assert attempt.returncode and "sha256" in attempt.stderr
    assert not (tmp_path / "home/calls").exists()


def test_unsigned_or_retargeted_manifests_never_download_an_archive(published, tmp_path):
    folder, stand_in = published
    publish(folder, "0.8.1")
    manifest = folder / "v0.8.1" / releases.manifest_name("0.8.1", releases.machine())
    original = manifest.read_bytes()
    with pytest.raises(releases.ReleaseError, match="different release"):
        releases.verify(PUBLIC_KEY, original, Path(str(manifest) + ".sig").read_bytes(),
                        "0.8.0", releases.machine())
    manifest.write_bytes(original + b" ")
    with pytest.raises(releases.ReleaseError, match="signature"):
        releases.fetch(stand_in.url, "0.8.1", tmp_path / "download", key=PUBLIC_KEY)
    assert not (tmp_path / "download").exists()


def test_an_unregistered_version_and_an_incompatible_home_never_win(tmp_path):
    target = installed(tmp_path, "0.8.2", "")
    home = tmp_path / "instance"
    home.mkdir()
    for text in ("0.8.10", "0.8.11", "0.8.12", "0.9.0"):
        source = fake_release(tmp_path, text)
        if text == "0.8.11":
            describe(source, text, formats={"file": 100})
        if text == "0.8.12":
            describe(source, text, features=[])
        target.place(source, text)
        if text != "0.9.0":
            target.switch(text)
    (home / "format.json").write_text(json.dumps(paths_module.home_formats()))
    assert target.newest(home, protocol=PROTOCOL, features=["interactive_terminal"]).name == "0.8.10"
    (target.release("0.8.10") / "release.json").write_text("{}")
    assert target.newest(home, protocol=PROTOCOL, features=["interactive_terminal"]).name == "0.8.2"
    with pytest.raises(InstallError, match="No verified"):
        target.newest(home, protocol=99)


def test_a_lost_lease_is_reaped_but_a_live_process_blocks_removal(tmp_path):
    target = installed(tmp_path, "0.8.0", "")
    command = signed_command(target, tmp_path / "bin")
    leases = target.leases / "0.8.0"
    leases.mkdir(parents=True)
    (leases / "stale.lease").touch()
    before = target.current.read_bytes()
    source = (
        "import time,sys;from installation.install_folder import hold_engine;"
        "from pathlib import Path;hold_engine(Path(sys.argv[1]) / 'versions/0.8.0');"
        "print('held',flush=True);time.sleep(30)"
    )
    p = subprocess.Popen([sys.executable, "-c", source, str(target.path)],
                         text=True, stdout=subprocess.PIPE,
                         env=dict(os.environ, PYTHONPATH=str(HERE)))
    try:
        assert p.stdout.readline().strip() == "held"
        with pytest.raises(Busy, match="running"):
            target.uninstall(lambda: pytest.fail("disabled before admission"))
        assert target.current.read_bytes() == before
        assert command.is_file()
    finally:
        p.kill()
        p.wait()
        p.stdout.close()
    target.uninstall(lambda: None)
    assert not command.exists() and not target.current.exists()


def test_desktop_owns_the_upgraded_generation_even_when_its_bundle_is_older(tmp_path):
    app = fake_release(tmp_path, "0.8.0")
    target = InstallFolder(tmp_path / "store")
    desktop = {"path": str(app / "bin/zero"), "kind": "appimage", "version": "0.8.0"}
    target.register(app, "desktop", desktop=desktop)
    assert target.state()["owners"] == {"desktop": True, "cli": False}
    command = signed_command(target, tmp_path / "bin")
    updated = fake_release(tmp_path, "0.8.1")
    describe(updated, "0.8.1", formats={"store_format": 100})
    target.add(updated, "0.8.1")
    assert target.register(app, "desktop", desktop=desktop) == target.release("0.8.1")
    home = tmp_path / "data"
    home.mkdir()
    (home / "format.json").write_text('{"store_format":100}')
    target.uninstall(lambda: None)
    assert not command.exists()
    assert target.state()["owners"] == {"desktop": True, "cli": False}
    assert target.newest(home) == target.release("0.8.1")
    assert (home / "format.json").read_text() == '{"store_format":100}'


def test_an_immutable_version_refuses_collisions_and_an_unowned_command(tmp_path):
    target = installed(tmp_path, "0.8.0", "")
    app = fake_release(tmp_path, "0.8.0", says="zero 0.8.1")
    unchanged = target.current.read_bytes()
    with pytest.raises(InstallError, match="Conflicting"):
        target.register(app, "desktop", desktop={"version": "0.8.0"})
    assert target.current.read_bytes() == unchanged
    command = tmp_path / "zero"
    command.write_text("mine")
    with pytest.raises(InstallError, match="different command"):
        signed_command(target, tmp_path)
    assert command.read_text() == "mine" and target.current.read_bytes() == unchanged


def test_a_broken_signature_is_never_installed_by_the_shell(published, tmp_path):
    folder, mirror = published
    publish(folder, "0.8.0")
    name = releases.manifest_name("0.8.0", releases.machine())
    (folder / "v0.8.0" / (name + ".sig")).write_bytes(b"x")
    assert run_install_sh(mirror, tmp_path).returncode != 0
    assert not (tmp_path / "home/calls").exists()


def test_an_install_updates_to_the_newest_release(published, tmp_path,
                                                 monkeypatch):
    folder, stand_in = published
    publish_runnable(folder, stand_in)
    profile = command_profile(tmp_path, stand_in)
    try:
        before = profile.store.current.read_bytes()
        preview = profile.run(profile.command, "update", "--check")
        assert "## 0.7.5.4\n\nRelease 0.7.5.4." in preview
        assert profile.store.current.read_bytes() == before and not profile.home.exists()
        said = profile.run(profile.command, "update")
        assert profile.store.current_version() == "0.7.5.4"
        assert "Updated ZERO 0.7.5.3 → 0.7.5.4." in said
        assert "## 0.7.5.4\n\nRelease 0.7.5.4." in said
        assert said.endswith("The updated server is running.")
        assert profile.hello()["version"] == "0.7.5.4"
    finally:
        profile.stop()


def test_the_newest_already_running_changes_nothing(published, tmp_path):
    folder, stand_in = published
    publish(folder, "0.7.5.3")
    target = installed(tmp_path, "0.7.5.3", stand_in.url)
    said = []
    assert update.update(target.release("0.7.5.3") / "zero", said.append) == 0
    assert said == ["Engine  0.7.5.3  ·  latest 0.7.5.3", "Desktop  ·  not installed",
                    "ZERO 0.7.5.3 is the newest release."]
    assert not target.transaction.exists()


def test_current_engine_can_update_an_older_home_without_a_running_server(published, tmp_path):
    folder, mirror = published
    publish(folder, "0.7.5.3")
    profile = command_profile(tmp_path, mirror)
    profile.home.mkdir(mode=0o700)
    old = dict(paths_module.home_formats(), store_format=14)
    config = profile.home / "config.toml"
    config.write_text("auto_check_updates = false\n", encoding="utf-8")
    stamp = profile.home / "format.json"
    stamp.write_text(json.dumps(old), encoding="utf-8")
    assert "latest 0.7.5.3" in profile.run(profile.command, "update", "--check")
    assert json.loads(stamp.read_bytes()) == old
    try:
        result = profile.run(profile.command, "update")
        assert "Verified home for ZERO 0.7.5.3." in result
        backup = Path(result.split("Home backup in ")[1].splitlines()[0])
        assert json.loads((backup / "format.json").read_bytes()) == old
        assert json.loads(stamp.read_bytes()) == paths_module.home_formats()
        assert profile.hello()["version"] == profile.store.current_version() == "0.7.5.3"
        assert not profile.store.transaction.exists()
    finally:
        profile.stop()


def test_a_failed_update_leaves_the_install_running(published, tmp_path):
    folder, stand_in = published
    archive = publish(folder, "0.7.5.4")
    Path(f"{archive}.sha256").write_text("0" * 64 + "  x\n")
    profile = command_profile(tmp_path, stand_in)
    before = profile.store.current.read_bytes()
    said = profile.run(profile.command, "update", success=False)
    assert profile.store.current_version() == "0.7.5.3"
    assert profile.store.current.read_bytes() == before and not profile.home.exists()
    assert said.splitlines()[-1].startswith("ZERO couldn't complete the update.")
    assert "sha256 differs" in said
    assert profile.run(profile.command, "--version") == "zero 0.7.5.3"


def test_a_mirror_is_where_an_install_updates_from(published, tmp_path, monkeypatch):
    folder, stand_in = published
    publish_runnable(folder, stand_in)
    profile = command_profile(tmp_path, stand_in, source="http://127.0.0.1:1")
    try:
        previous = profile.start()
        assert previous["version"] == "0.7.5.3"
        assert "Updated ZERO" in profile.run(profile.command, "update")
        assert profile.store.current_version() == "0.7.5.4"
        assert profile.hello()["version"] == "0.7.5.4"
        assert profile.hello()["pid"] != previous["pid"]
    finally:
        profile.stop()


# zero install, install.sh and zero uninstall


def test_a_release_unpacked_anywhere_installs_itself(tmp_path, monkeypatch):
    unpacked = fake_release(tmp_path / "Downloads", "0.7.5.3")
    target = InstallFolder(tmp_path / "install")
    directory = tmp_path / "test bin"
    assert zero.install_release(unpacked, directory, target.path) == 0
    placed = target.release("0.7.5.3")
    assert (placed / "bin/zero").exists() and unpacked.exists()
    assert zero.install_release(placed, directory, target.path) == 0
    assert target.state()["current"] == "versions/0.7.5.3"
    assert (directory / "zero").read_bytes() == (placed / "bin/zero").read_bytes()
    assert not (directory / "zero").is_symlink()
    assert (directory / "zero.store").read_text() == "../install\n"


def test_install_sh_fetches_checks_and_hands_over(published, tmp_path):
    folder, stand_in = published
    publish(folder, "0.7.5.3")
    done = run_install_sh(stand_in, tmp_path, "--bin", str(tmp_path / "bin"))
    assert done.returncode == 0, done.stderr
    calls = (tmp_path / "home" / "calls").read_text().split()
    assert calls[0].endswith("/zero-0.7.5.3/bin/zero")
    assert calls[1:] == ["install", "--bin", str(tmp_path / "bin")]


def test_guide_version_flag_selects_the_download_only(published, tmp_path):
    folder, stand_in = published
    publish(folder, "0.8.0")
    publish(folder, "0.8.1")
    guide = (HERE / "docs/users-guide.md").read_text(encoding="utf-8")
    assert r".\install.ps1 -Version 0.8.0" in guide
    assert "sh install.sh --version 0.8.0" in guide
    done = run_install_sh(stand_in, tmp_path, "--version", "0.8.0")
    assert done.returncode == 0, done.stderr
    calls = (tmp_path / "home/calls").read_text(encoding="utf-8").split()
    assert calls[0].endswith("/zero-0.8.0/bin/zero")
    assert calls[1:] == ["install"]


def test_install_sh_refuses_an_archive_whose_sum_differs(published, tmp_path):
    folder, stand_in = published
    archive = publish(folder, "0.7.5.3")
    Path(f"{archive}.sha256").write_text("0" * 64 + "  x\n")
    done = run_install_sh(stand_in, tmp_path)
    assert done.returncode == 1
    assert "sha256 isn't the one its release states" in done.stderr
    assert not (tmp_path / "home" / "calls").exists()


def run_install_sh(stand_in, tmp_path, *args):
    """install.sh with the stand-in as its mirror; a stand-in bwrap on the
    PATH, which it only looks for."""
    tools = tmp_path / "tools"
    script(tools / "bwrap", "exit 0\n")
    env = {**os.environ, "HOME": str(tmp_path / "home"),
           releases.MIRROR_ENV: stand_in.url,
           "PATH": f"{tools}{os.pathsep}{os.environ['PATH']}"}
    installer = tmp_path / "install.sh"
    installer.write_bytes(build.installer(HERE, "install.sh", PUBLIC_KEY))
    return subprocess.run(["sh", str(installer), *args], env=env,
                          capture_output=True, text=True, timeout=60)


def test_uninstall_removes_the_command_and_the_releases(tmp_path, monkeypatch,
                                                       capsys):
    target = installed(tmp_path, "0.7.5.3", "")
    command = signed_command(target, tmp_path / "home" / ".local" / "bin")
    monkeypatch.setattr(zero, "ROOT", target.release("0.7.5.3") / "zero")
    assert zero.uninstall() == 0
    assert not command.exists() and not target.path.exists()
    assert "ZERO's home stays in" in capsys.readouterr().out


def test_documented_uninstall_retires_only_the_stopped_homes_listener(tmp_path):
    profile = Profile(tmp_path / "command", "http://127.0.0.1:1")
    profile.run(runnable(tmp_path / "engine") / "bin/zero", "install")
    profile.home.mkdir(mode=0o700, exist_ok=True)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    config = profile.home / "config.toml"
    config.write_text(f"[http_door]\nport = {port}\n", encoding="utf-8")
    host = WebHost(profile.store, profile.home)
    listener = None
    try:
        profile.start()
        listener = subprocess.Popen([profile.command, "http-door", "serve"], cwd=profile.root, env=profile.env)
        live = eventually(host.active)
        assert live["port"] == port
        profile.run(profile.command, "uninstall", success=False)
        assert host.active() == live and profile.command.exists()
        profile.run(profile.command, "server", "stop")
        assert host.active() == live
        profile.run(profile.command, "uninstall")
        assert listener.wait(timeout=5) == 0
        assert host.active() is None
        profile.removed()
        assert config.is_file()
    finally:
        if listener and listener.poll() is None:
            listener.terminate()
            listener.wait(timeout=5)
        if profile.dispatcher.exists():
            profile.stop()


def test_install_download_selects_a_fresh_store_but_keeps_desktops_engine(tmp_path, capsys):
    download = fake_release(tmp_path, "0.8.0")
    fresh = InstallFolder(tmp_path / "fresh")
    assert zero.install_release(download, tmp_path / "bin", fresh.path) == 0
    assert fresh.current_version() == "0.8.0"
    existing = InstallFolder(tmp_path / "shared")
    app = fake_release(tmp_path, "0.8.1")
    desktop = {"path": str(app / "bin/zero"), "kind": "appimage", "version": "0.8.1"}
    existing.register(app, "desktop", desktop=desktop)
    assert zero.install_release(download, tmp_path / "shared-bin", existing.path) == 0
    assert existing.current_version() == "0.8.1"
    assert existing.state()["owners"] == {"cli": True, "desktop": True}
    assert not existing.release("0.8.0").exists()
    assert "Installed ZERO 0.8.1." in capsys.readouterr().out


# Where ZERO runs from


def test_a_release_folder_is_known_by_its_release_json(tmp_path):
    release = fake_release(tmp_path, "0.7.5.3")
    assert paths_module.release_folder(release / "zero") == release
    assert paths_module.release_folder(HERE) is None


def test_a_workflow_runs_the_release_it_is_a_command_of(tmp_path, monkeypatch):
    target = installed(tmp_path, "0.7.5.3", "")
    code = target.release("0.7.5.3") / "zero"
    monkeypatch.setattr(paths_module, "__file__", str(code / "paths.py"))
    command = signed_command(target, tmp_path / "bin")
    assert paths_module.zero_command(lambda name: str(command)) == "zero"
    elsewhere = tmp_path / "other"
    script(elsewhere, "exec /usr/bin/zero\n")
    assert paths_module.zero_command(lambda name: str(elsewhere)) == str(
        paths_module.release_command(target.release("0.7.5.3")))


def test_the_build_names_the_python_too(monkeypatch):
    from protocol import version

    first = version.build_hash()
    monkeypatch.setattr(sys, "version", sys.version + " (another build)")
    assert version.build_hash() != first


def test_launch_checks_ownership_and_pinned_descriptor_but_hashes_payload_at_admission(tmp_path, monkeypatch):
    target = installed(tmp_path, "0.8.0", "")
    source = fake_release(target.scratch(), "0.8.1")
    entry = source / "zero/server/main.py"
    entry.parent.mkdir()
    entry.write_text("original", encoding="utf-8")
    describe(source, "0.8.1")
    target.add(source, "0.8.1")
    current = target.release("0.8.1")
    assert target.newest(tmp_path) == current
    (current / "zero/server/main.py").write_text("damaged", encoding="utf-8")
    with monkeypatch.context() as probe:
        probe.setattr(install_folder, "content_hash", lambda *a: pytest.fail("walked the engine"))
        assert target.newest(tmp_path) == target.newest(tmp_path, version="0.8.1") == current
    with pytest.raises(InstallError, match="inventory"):
        target.register(current, "cli", bin_folder=tmp_path / "bin")
    with pytest.raises(InstallError, match="inventory"):
        target.place(current, "0.8.1")
    from installation import coordinator
    with pytest.raises(InstallError, match="inventory"):
        coordinator.previous_engine(target, {"expected_generation": "0.8.1"})
    (current / "zero/server/main.py").write_text("original", encoding="utf-8")
    marker = current / (install_folder.OWNED_PREFIX + target.ownership()["0.8.1"]["token"])
    marker.rmdir()
    assert target.newest(tmp_path).name == "0.8.0"
    with pytest.raises(InstallError, match="No verified"):
        target.newest(tmp_path, version="0.8.1")
    marker.mkdir()
    (current / "release.json").write_text("{}", encoding="utf-8")
    assert target.newest(tmp_path).name == "0.8.0"


def test_unchanged_desktop_reuses_its_registration(tmp_path, monkeypatch):
    target = InstallFolder(tmp_path / "store")
    source = fake_release(tmp_path, "0.8.0")
    shell = dict(kind="deb", path=str(tmp_path / "desktop"), version="0.8.0", revision=1)
    assert target.desktop_engine(source, shell, tmp_path) == target.release("0.8.0")
    with monkeypatch.context() as probe:
        probe.setattr(install_folder, "content_hash", lambda *a: pytest.fail("walked the engine"))
        assert target.desktop_engine(source, shell, tmp_path) == target.release("0.8.0")
    (source / "zero/CHANGELOG.md").write_text("changed")
    with pytest.raises(InstallError, match="inventory"):
        target.desktop_engine(source, dict(shell, revision=2), tmp_path)


def test_first_registration_checks_one_copy_and_tries_it_before_selection(tmp_path, monkeypatch):
    store = InstallFolder(tmp_path / "store")
    source = fake_release(tmp_path, "0.8.0")
    final = store.release("0.8.0")
    progress, walks = [], []
    content_hash = install_folder.content_hash
    trial = install_folder.try_release

    def inventory(folder):
        walks.append(folder)
        return content_hash(folder)

    def exercise(folder, version):
        assert walks == [folder] and not final.exists()
        assert not store.ownership()
        assert not store.current.exists()
        assert not store.state()["verified"]
        return trial(folder, version)

    monkeypatch.setattr(install_folder, "content_hash", inventory)
    monkeypatch.setattr(install_folder, "try_release", exercise)
    shell = dict(kind="deb", path=str(tmp_path / "desktop"), version="0.8.0", revision=1)
    assert store.desktop_engine(source, shell, None, progress=progress.append) == final
    assert len(walks) == 1 and walks[0].is_relative_to(store.incoming)
    assert progress == ["copy", "verify", "test", "place", "register"]
    assert store.current_version() == "0.8.0"


def test_a_corrupt_embedded_copy_is_never_executed_or_published(tmp_path, monkeypatch):
    store = InstallFolder(tmp_path / "store")
    source = fake_release(tmp_path, "0.8.0")
    copy_in = store.copy_in

    def damage(folder):
        staged = copy_in(folder)
        (staged / "zero/CHANGELOG.md").write_text("changed")
        return staged

    monkeypatch.setattr(store, "copy_in", damage)
    monkeypatch.setattr(install_folder, "try_release", lambda *a: pytest.fail("unverified execution"))
    with pytest.raises(InstallError, match="inventory"):
        store.register(source, "cli", bin_folder=tmp_path / "bin")
    assert not store.current.exists() and not store.ownership()


def test_windows_wizard_registers_only_a_new_store_without_opening_a_home(tmp_path, monkeypatch):
    from apps.http_door import desktop

    store = InstallFolder(tmp_path / "store")
    source = fake_release(tmp_path / "application/resources", "0.8.0")
    describe(source, "0.8.0", shell_revision="snapshot")
    app = source.parent.parent / "ZERO.exe"
    app.touch()
    monkeypatch.setattr(install_folder, "release_folder", lambda: source)
    monkeypatch.setattr(install_folder, "default_folder", lambda: store.path)
    monkeypatch.setattr(desktop, "Paths", lambda: pytest.fail("opened the user's home"))
    monkeypatch.setattr(install_folder, "home_stamp", lambda *_: pytest.fail("read a home stamp"))
    with pytest.raises(ValueError):
        desktop.prepare_installation(str(tmp_path / "other.exe"))
    desktop.prepare_installation(str(app))
    assert store.state()["owners"] == {"cli": False, "desktop": True}
    assert store.state()["shell"]["path"] == str(app)
    assert not store.state().get("command")
    for marker in (store.current, store.transaction, store.uninstalling):
        store.current.unlink(missing_ok=True)
        marker.write_text("reserved", encoding="utf-8")
        desktop.prepare_installation(str(app))
        assert marker.read_text(encoding="utf-8") == "reserved"
        marker.unlink()


def test_stable_dispatch_survives_collection_of_the_source_generation(tmp_path):
    target = installed(tmp_path, "0.8.0", "")
    command = signed_command(target, tmp_path / "bin")
    before = command.read_bytes()
    for version in ("0.8.1", "0.8.2"):
        target.add(fake_release(target.scratch(), version), version)
    assert not target.release("0.8.0").exists()
    signed_command(target, tmp_path / "bin")
    assert command.read_bytes() == before
    assert target.current_version() == "0.8.2"
    launcher = target.path / "launcher/zero"
    launcher.write_bytes(b"replacement")
    with pytest.raises(InstallError, match="different command"):
        signed_command(target, tmp_path / "bin")
    assert launcher.read_bytes() == b"replacement"


def test_failed_path_registration_preserves_dotfiles_and_rolls_back_the_command(tmp_path, monkeypatch):
    home = Path.home()
    monkeypatch.setenv("SHELL", "/bin/bash")
    original = b"export NOTHING=\xff\n"
    (home / ".profile").write_bytes(original)
    (home / ".bashrc").symlink_to(home / ".profile")
    store = InstallFolder(tmp_path / "store")
    source = fake_release(tmp_path, "0.8.0")
    with pytest.raises(OSError, match="custom PATH"):
        store.register(source, "cli")
    assert (home / ".profile").read_bytes() == original
    assert not store.current.exists()
    assert not (home / ".local/bin/zero").exists()
    assert not (home / ".local/bin/zero.store").exists()
    assert not (store.path / "launcher/zero").exists()
    (home / ".bashrc").unlink()
    store.register(source, "cli")
    assert b"ZERO command" in (home / ".profile").read_bytes()
    store.uninstall(lambda: None)
    assert (home / ".profile").read_bytes() == original


def test_a_closed_release_mirror_reports_failure_and_keeps_the_installed_pointer(tmp_path):
    with StandIn(tmp_path) as mirror:
        target = installed(tmp_path, "0.8.0", mirror.url)
    before = target.current.read_bytes()
    output = []
    assert update.update_release(target.release("0.8.0"), output.append) == 1
    assert "couldn't reach" in "\n".join(output)
    assert target.current.read_bytes() == before


@pytest.mark.parametrize("folder", ["launcher", "leases", "versions/0.8.0/bin", ".incoming/work"])
def test_command_location_cannot_be_collected_with_a_generation(tmp_path, folder):
    source = fake_release(tmp_path, "0.8.0")
    store = InstallFolder(tmp_path / "store")
    with pytest.raises(InstallError, match="private engine"):
        store.register(source, "cli", bin_folder=store.path / folder)
    assert not store.path.exists()


def test_collecting_from_an_old_client_preserves_its_own_engine_and_the_selected_one(tmp_path, monkeypatch):
    store = installed(tmp_path, "0.8.0", "")
    monkeypatch.setattr(install_folder, "release_folder", lambda: store.release("0.8.0"))
    for version in ("0.8.1", "0.8.2"):
        store.add(fake_release(store.scratch(), version), version)
    store.tidy(set())
    assert set(store.state()["verified"]) == {"0.8.0", "0.8.2"}
    assert store.current_version() == "0.8.2"
    assert store.release("0.8.0").exists()


def test_a_shell_upgrade_cannot_skip_the_engine_home_transaction(tmp_path):
    target = installed(tmp_path, "0.8.0", "")
    app = fake_release(tmp_path, "0.8.1")
    describe(app, "0.8.1", formats={"store_format": 100})
    desk = {"path": str(app / "bin/zero"), "kind": "appimage", "version": "0.8.1"}
    assert target.register(app, "desktop", desktop=desk) == target.release("0.8.0")
    assert target.current_version() == "0.8.0"
    assert not target.release("0.8.1").exists()
    assert target.state()["shell"] == desk


def test_custom_install_never_adopts_or_collects_unrelated_directories(tmp_path):
    store = InstallFolder(tmp_path / "custom")
    collision = store.release("1.2.3")
    unrelated = [collision, store.path / ".zero-removed-user",
                 store.versions / ".zero-removed-0123456789abcdefabcd1234"]
    for directory in unrelated:
        directory.mkdir(parents=True)
        (directory / "notes.txt").write_text("mine", encoding="utf-8")

    with pytest.raises(InstallError, match="Unowned"):
        store.register(fake_release(tmp_path, "1.2.3"), "cli", bin_folder=tmp_path / "bin")
    assert not store.current.exists()
    store.register(fake_release(tmp_path, "0.8.0"), "cli", bin_folder=tmp_path / "bin")
    store.collect_pending()
    store.tidy(set())
    store.uninstall(lambda: None)
    for directory in unrelated:
        assert (directory / "notes.txt").read_text(encoding="utf-8") == "mine"


@pytest.mark.parametrize("recovery", ["uninstall", "register", "replacement"])
def test_final_uninstall_recovers_after_generation_rename(tmp_path, monkeypatch, recovery):
    store = InstallFolder(tmp_path / "store")
    bin_folder = tmp_path / "bin"
    original = store.register(fake_release(tmp_path, "0.8.0"), "cli", bin_folder=bin_folder)
    command = Path(store.state()["command"])
    owned = store.ownership()
    _, removed = store.owned_paths("0.8.0", owned["0.8.0"])
    rmtree = install_folder.shutil.rmtree
    disabled = []

    def interrupt(path, *args, **kwargs):
        if path == removed:
            assert removed.is_dir() and not original.exists()
            raise PermissionError("interrupted removal")
        return rmtree(path, *args, **kwargs)

    with monkeypatch.context() as fault:
        fault.setattr(install_folder.shutil, "rmtree", interrupt)
        with pytest.raises(PermissionError, match="interrupted removal"):
            store.uninstall(lambda: disabled.append(True))

    store = InstallFolder(store.path)
    assert disabled == [True] and store.ownership() == owned
    assert not store.current.exists()
    store.collect_pending()
    source = fake_release(tmp_path, "0.8.1")
    if recovery == "replacement":
        removed.rename(tmp_path / "original")
        removed.mkdir()
        notes = removed / "notes.txt"
        notes.write_bytes(b"private")
        with pytest.raises(InstallError, match="Unowned"):
            store.register(source, "cli", bin_folder=bin_folder)
        assert notes.read_bytes() == b"private" and command.exists()
        return
    if recovery == "uninstall":
        store.uninstall(lambda: pytest.fail("disabled twice"))
        assert not command.exists() and not removed.exists()
        assert not store.ownership()
    selected = store.register(source, "cli", bin_folder=bin_folder)
    assert selected == store.release("0.8.1") == store.newest(tmp_path / "home")
    assert command.read_bytes() == (source / "bin/zero").read_bytes()
    assert not removed.exists() and list(store.ownership()) == ["0.8.1"]


def test_uninstall_resumes_if_pointer_sync_fails_before_retirement(tmp_path, monkeypatch):
    store = InstallFolder(tmp_path / "store")
    generation = store.register(fake_release(tmp_path, "0.8.0"), "cli", bin_folder=tmp_path / "bin")
    registration = store.current.read_bytes()
    sync = paths_module.sync_folder

    def interrupt(folder, *, required=False):
        if folder == store.path and not store.current.exists():
            assert required
            raise OSError("interrupted sync")
        sync(folder, required=required)

    with monkeypatch.context() as fault:
        fault.setattr(paths_module, "sync_folder", interrupt)
        with pytest.raises(OSError, match="interrupted sync"):
            store.uninstall(lambda: None)
    assert store.uninstalling.read_bytes() == registration and generation.is_dir()
    assert not store.current.exists()
    InstallFolder(store.path).uninstall(lambda: pytest.fail("disabled twice"))
    assert not store.path.exists()


@pytest.mark.parametrize("recovery", ["uninstall", "register"])
def test_uninstall_recovery_requires_durable_pointer_withdrawal(tmp_path, monkeypatch, recovery):
    store = InstallFolder(tmp_path / "store")
    bin_folder = tmp_path / "bin"
    generation = store.register(fake_release(tmp_path, "0.8.0"), "cli", bin_folder=bin_folder)
    replacement = fake_release(tmp_path, "0.8.1")
    registration = store.current.read_bytes()
    command = Path(store.state()["command"])
    original = command.read_bytes()
    owned = store.ownership()
    directory = store.path.stat()
    sync = paths_module.files.sync

    def fail_directory_sync(handle):
        if os.path.samestat(directory, paths_module.files.fstat(handle)):
            raise OSError("persistent directory sync failure")
        sync(handle)

    def retry():
        fresh = InstallFolder(store.path)
        if recovery == "uninstall":
            fresh.uninstall(lambda: pytest.fail("disabled twice"))
        else:
            fresh.register(replacement, "cli", bin_folder=bin_folder)

    with monkeypatch.context() as fault:
        fault.setattr(paths_module.files, "sync", fail_directory_sync)
        for attempt in (lambda: store.uninstall(lambda: None), retry, retry):
            with pytest.raises(OSError, match="persistent directory sync failure"):
                attempt()
            assert not store.current.exists()
            assert generation.is_dir() and store.ownership() == owned
            assert command.read_bytes() == original
            assert store.uninstalling.read_bytes() == registration
    retry()
    assert not generation.exists() and not store.uninstalling.exists()
    if recovery == "register":
        assert store.newest(tmp_path / "home") == store.release("0.8.1")
    else:
        assert not store.path.exists() and not command.exists()


def test_uninstall_retains_proof_until_command_removal_completes(tmp_path, monkeypatch):
    store = InstallFolder(tmp_path / "store")
    bin_folder = tmp_path / "bin"
    source = fake_release(tmp_path, "0.8.0")
    store.register(source, "cli", bin_folder=bin_folder)
    command = Path(store.state()["command"])
    link = command.with_name("zero.store")
    retire = install_folder.native.retire

    def interrupt(paths, **options):
        if command in paths:
            command.unlink()
            raise PermissionError("interrupted after command")
        retire(paths, **options)

    with monkeypatch.context() as fault:
        fault.setattr(install_folder.native, "retire", interrupt)
        with pytest.raises(PermissionError, match="after command"):
            store.uninstall(lambda: None)
    assert not command.exists() and link.exists()
    command.write_bytes(b"replacement")
    with pytest.raises(InstallError, match="registered command has changed"):
        store.register(source, "cli", bin_folder=bin_folder)
    assert command.read_bytes() == b"replacement"
    command.unlink()
    store.uninstall(lambda: pytest.fail("disabled twice"))
    assert not link.exists() and not store.path.exists()


def test_generation_ownership_precedes_publication_and_rejects_replacement(tmp_path, monkeypatch):
    store = installed(tmp_path, "0.8.0", "")
    command = signed_command(store, tmp_path / "bin")
    staged = fake_release(store.scratch(), "0.8.1")
    target = store.release("0.8.1")
    replace = install_folder.files.replace

    def interrupt(source, dest, **kw):
        if dest == target:
            assert store.ownership()[target.name]["identity"] == install_folder.directory_identity(staged)
            replace(source, dest, **kw)
            raise InterruptedError
        return replace(source, dest, **kw)

    with monkeypatch.context() as probe:
        probe.setattr(install_folder.files, "replace", interrupt)
        with pytest.raises(InterruptedError):
            store.place(staged, target.name)
    saved = tmp_path / "saved"
    target.rename(saved)
    target.mkdir()
    notes = target / "notes.txt"
    notes.write_text("private", encoding="utf-8")
    store = InstallFolder(store.path)
    for call in (store.collect_pending, lambda: store.uninstall(lambda: pytest.fail("disabled"))):
        with pytest.raises(InstallError, match="Unowned"):
            call()
        assert command.exists() and notes.read_text(encoding="utf-8") == "private"
    # ext4 can reuse the exact inode when a directory is deleted and
    # recreated. Exercise that case on filesystems that allocate a new one.
    with monkeypatch.context() as probe:
        recycled = install_folder.directory_identity(saved)
        probe.setattr(install_folder, "directory_identity", lambda path: recycled)
        with pytest.raises(InstallError, match="Unowned"):
            store.collect_pending()
        assert notes.read_text(encoding="utf-8") == "private"
    target.rename(tmp_path / "mine")
    saved.rename(target)
    store.collect_pending()
    assert not target.exists() and list(store.ownership()) == ["0.8.0"]
