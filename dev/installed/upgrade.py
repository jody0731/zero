"""A synthetic next release derived from the native candidate, never uploaded.

Only a disposable branch publisher may sign the fixture. The tested interpreter,
wheel payload and launchers are those already built for both tracks.
"""

import argparse
from contextlib import contextmanager
import json
from pathlib import Path
import shutil
import subprocess
import sys

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import build_release as build
from dev.installed.proof import CLI, CURRENT, MACHINE, PYTHON, SRC, Profile, eventually, run, scratch
from dev.releases_stand_in import StandIn
from installation import install_folder, releases, transaction as tx
from operating_system import SYSTEM
from paths import home_formats
from protocol import version


NEXT = "0.8.1"
FORMAT = home_formats()["store_format"]
NOTES = f"## {NEXT}\n\nKeep the constellation together across a restart."
MARKER = "copper · lantern · seed"
PROFILE_SCRIPT = r"""
import sys
sys.path.insert(0, sys.argv[1])
from custody import CustodyStore
import paths

paths.Paths().make()
store = CustodyStore(paths.custody_dir())
labels = dict(ref_id="service:trial", label="Installed proof", owner="service",
              kind="service_secret", target="trial", url="https://example.test/v1",
              parts=["token"], sites=["example.test"], username="", description="")
value = {"token": "synthetic-slot-for-installed-proof"}
if sys.argv[2] == "seed":
    store.save("add", labels, value)
assert store.registry()["file_format"] == 3
assert store.get_secret("service:trial") == value
"""


def profile_command(profile, script, *args):
    engine = profile.store.release(profile.store.current_version())
    return profile.run(engine / PYTHON, "-I", "-B", "-X", "utf8", "-c", script, engine / "zero", *args)


def seed(profile):
    profile_command(profile, PROFILE_SCRIPT, "seed")
    (profile.home / "ZERO.md").write_text(MARKER, encoding="utf-8")
    (profile.home / "config.toml").write_text("auto_check_updates = false\n", encoding="utf-8")
    assert (profile.home / "custody/auth.local.json").exists()


def verify(profile, expected, *, offline=True):
    assert profile.store.current_version() == expected
    assert (profile.home / "ZERO.md").read_text(encoding="utf-8") == MARKER
    profile_command(profile, PROFILE_SCRIPT, "check")
    assert not any(profile.home.glob(".update-staging-*"))
    assert not (profile.home / ".update-staging.json").exists()
    stamp = json.loads((profile.home / "format.json").read_bytes())
    assert stamp["store_format"] == (FORMAT if expected == CURRENT else FORMAT + 1)
    assert not profile.store.transaction.exists()
    if offline:
        assert "Verified" in profile.run(profile.dispatcher, "doctor", "--verify", "--home", profile.home)


def edit(path, old, new):
    text = path.read_text(encoding="utf-8")
    assert text.count(old) == 1, (path, old)
    path.write_text(text.replace(old, new), encoding="utf-8")


def desktop_source(root):
    # Produce a genuinely changed shell. Only the disposable fixture carries a
    # new release number and artwork. Its engine still uses the same runtime.
    for relative in version.shipped_files(SRC):
        if relative.parts[0] == ".github":
            continue
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(SRC / relative, target)
    desktop = root / "apps/desktop"
    for name in ("package.json", "package-lock.json"):
        file = desktop / name
        value = json.loads(file.read_bytes())
        value["version"] = NEXT
        if name == "package-lock.json":
            value["packages"][""]["version"] = NEXT
        file.write_text(json.dumps(value, indent=2), encoding="utf-8")
    edit(desktop / "main.js", 'tray.setToolTip("ZERO");', 'tray.setToolTip("ZERO · Updated");')
    return build.shell_revision(root)


def next_engine(work):
    target = work / "upgrade"
    engine = target / "engine"
    assert (work / "candidate.key").is_file(), "Use a disposable branch publisher for proof releases"
    key = build.publisher(work)
    if not engine.exists():
        shutil.copytree(work / "engine", engine)
        code = engine / "zero"
        history = code / "CHANGELOG.md"
        history.write_text(NOTES + "\n\n" + history.read_text(encoding="utf-8"), encoding="utf-8")
        edit(code / "server/store.py", f"FILE_FORMAT = {FORMAT}\n", f"FILE_FORMAT = {FORMAT + 1}\n")
        edit(code / "paths.py", f'"store_format": {FORMAT},', f'"store_format": {FORMAT + 1},')
        # Run on the packaging host without importing the application or its SDKs.
        previous = tuple(range(13, FORMAT))
        edit(code / "home_update.py", f"PREVIOUS_STORES = {previous}",
             f"PREVIOUS_STORES = {(*previous, FORMAT)}")
        descriptor = install_folder.release_file(engine)
        assert descriptor["public_key"] == build.pem(key)
        descriptor["formats"]["store_format"] += 1
        revision = desktop_source(target / "src")
        assert revision != descriptor["shell_revision"]
        descriptor.update(version=NEXT, shell_revision=revision, payload=install_folder.content_hash(engine))
        (engine / "release.json").write_text(json.dumps(descriptor, sort_keys=True) + "\n", encoding="utf-8")
        build.archive(engine, target / "public", NEXT)
    return target


def sign(work, *, desktop=False):
    target = next_engine(work)
    output = target / "public"
    descriptor = install_folder.verify_tree(target / "engine", NEXT)
    metadata = output / f"zero-{NEXT}-{MACHINE}.json"
    files = []
    if desktop:
        run(shutil.which("node"), target / "src/packaging/desktop.cjs", target, timeout=1200, cwd=target)
        for extension in build.TARGET[install_folder.DESKTOP]:
            package = f"zero-{NEXT}-{MACHINE}.{extension}"
            files.append(output / package)
            shutil.copyfile(target / "desktop" / package, files[-1])
        print("Verified second native shell build for the disposable release", flush=True)
    metadata.write_text(json.dumps(dict(engine=descriptor, desktop=NEXT, notes=NOTES,
                                        packages=build.desktop_files(files),
                                        shell_revision=descriptor["shell_revision"])) + "\n",
                        encoding="utf-8")
    build.seal(output, build.publisher(work), [output / releases.archive_name(NEXT), metadata, *files], NEXT)


@contextmanager
def published(work, directory):
    root = directory / "releases"
    root.mkdir()
    for version, folder in ((CURRENT, work / "public"), (NEXT, work / "upgrade/public")):
        destination = root / ("v" + version)
        destination.mkdir()
        for file in folder.iterdir():
            (destination / file.name).hardlink_to(file)
    with StandIn(root) as mirror:
        mirror.select(CURRENT)
        yield mirror


PREPARE = r"""
import sys
sys.path.insert(0, sys.argv[1])
from installation import discovery, install_folder, transaction
from paths import Paths

locations = Paths().for_server()
store = install_folder.installed()
found = discovery.check(store)
assert not found.get("check_error"), found
request = transaction.request(locations.home, "proof", store.current_version(), found["latest"])
transaction.prepare(store, locations, request, found["digest"])
"""

LEASE = r"""
from pathlib import Path
import sys
sys.path.insert(0, sys.argv[1])
from installation import install_folder
install_folder.hold_engine()
Path(sys.argv[2]).touch()
sys.stdin.buffer.read(1)
"""


@contextmanager
def hold(profile):
    """A genuine older client lease, independent of the killed processes."""
    old = profile.store.release(CURRENT)
    ready = profile.root / "held"
    with subprocess.Popen([old / PYTHON, "-I", "-B", "-c", LEASE, old / "zero", ready],
                          cwd=profile.root, env=profile.env, stdin=subprocess.PIPE) as client:
        try:
            eventually(ready.exists)
            yield
        finally:
            client.communicate(timeout=20)
            assert client.returncode == 0


def interrupted(profile, boundary):
    target = profile.store.release(NEXT)
    marker = profile.root / boundary
    script = Path(__file__).with_name("interrupt.py")
    args = [target / PYTHON, "-I", "-B", "-X", "utf8", script, target / "zero", boundary, boundary, marker]
    with subprocess.Popen(args, cwd=profile.root, env=profile.env, stdin=subprocess.PIPE) as proc:
        try:
            eventually(lambda: marker.is_file() or proc.poll() is not None, 120)
            assert proc.poll() is None and marker.read_text(encoding="utf-8") == boundary, boundary
        finally:
            if proc.poll() is None:
                proc.kill()
            assert proc.wait(timeout=20) != 0


def crash_proof(work, temp, mirror):
    profile = Profile(temp / "recovery", mirror.url)
    profile.run(work / "engine/bin" / CLI, "install", "--bin", profile.command.parent)
    store = profile.store
    mirror.select(NEXT)
    seed(profile)
    profile_command(profile, PREPARE)
    old, journal = store.current.read_bytes(), tx.pending(store)
    assert journal["phase"] == tx.PREPARED
    source = temp / "snapshot"
    shutil.copytree(profile.home, source)
    with hold(profile):
        before = (tx.MAINTAIN, "mid-swap", "before-home")
        after = ("after-home", tx.COMMIT, "before-pointer", "after-pointer", tx.RESTART, "after-receipt")
        for boundary in before + after:
            # Rewind only the disposable fixture. Each run starts from the
            # same actual prepared pair of fully verified installed engines.
            store.current.write_bytes(old)
            shutil.rmtree(profile.home)
            shutil.copytree(source, profile.home)
            tx.save(store, dict(journal, operation_id=boundary), tx.PREPARED)
            expected = CURRENT if boundary in before else NEXT
            try:
                interrupted(profile, boundary)
                assert store.transaction.exists()
                if boundary in ("mid-swap", "before-home"):
                    assert any(profile.home.glob(".update-staging-*/swap.json"))
                switched = boundary in ("after-pointer", tx.RESTART, "after-receipt")
                assert store.current_version() == (NEXT if switched else CURRENT)
                # A real dispatcher runs recovery *before* home validation.
                assert profile.run(profile.command, "--version") == "zero " + expected
                eventually(lambda: not store.transaction.exists(), 120)
                result = tx.receipt(store, profile.home, boundary)
                assert result["phase"] == ("failed" if boundary in before else "complete"), result
                if expected == NEXT:
                    assert profile.hello()["version"] == NEXT
                    assert store.checked(CURRENT)["version"] == CURRENT
            finally:
                if store.current_version() == NEXT:
                    profile.stop()
            verify(profile, expected)
            if expected == CURRENT:
                # Recovery must collect an uncommitted target. Re-stage from
                # the signed archive for the next independent interruption.
                eventually(lambda: not store.release(NEXT).exists(), 45)
                profile_command(profile, PREPARE)
                fresh = tx.pending(store)
                assert fresh["phase"] == tx.PREPARED and fresh["descriptor"] == journal["descriptor"]
                journal = fresh
            print("Verified coordinator kill", boundary, "→", expected, flush=True)
    old_folder = store.release(CURRENT)
    with (old_folder / "release.json").open("rb") as locked:
        assert profile.run(profile.command, "--version") == "zero " + NEXT
        assert list(store.state()["verified"]) == [NEXT]
        if SYSTEM == "windows":
            assert locked.read() and (old_folder.exists() or any(store.versions.glob(".zero-removed-*")))
    eventually(lambda: not old_folder.exists() and not any(store.versions.glob(".zero-removed-*")), 45)
    print("Verified leased generation retention and eventual retirement", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work", type=Path, required=True)
    work = parser.parse_args().work.resolve()
    from dev.installed.survivors import prove

    sign(work, desktop=True)
    with scratch(work) as temp, published(work, temp) as mirror:
        crash_proof(work, temp, mirror)
        prove(work, temp, mirror)
