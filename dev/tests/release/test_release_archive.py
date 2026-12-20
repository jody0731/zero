"""One engine, two tracks, three independently built native targets."""

import hashlib
import importlib.util
import io
import json
import sys
import tarfile
from pathlib import Path

import pytest

import build_release as build
from installation import install_folder, releases
from dev import release


def test_transport_bytecode_is_checked_relocatable_and_local_to_the_packaged_runtime(tmp_path, monkeypatch):
    library = tmp_path / "python/lib"
    library.mkdir(parents=True)
    module = library / "client_module.py"
    module.write_text("answer = 42\n", encoding="utf-8")
    external = tmp_path / "external.py"
    external.write_text("answer = 0\n", encoding="utf-8")
    names = [None, str(external), str(module), str(module), str(library / "extension.so")]
    monkeypatch.setattr(build.subprocess, "check_output", lambda args: json.dumps(names))
    build.compile_startup(Path(sys.executable), library, tmp_path)
    assert not (tmp_path / "__pycache__").exists()
    data = Path(importlib.util.cache_from_source(str(module))).read_bytes()
    assert data[:4] == importlib.util.MAGIC_NUMBER
    assert int.from_bytes(data[4:8], "little") == 3
    assert data[8:16] == importlib.util.source_hash(module.read_bytes())
    assert bytes(str(tmp_path), "utf-8") not in data


def test_startup_bytecode_follows_server_imports_without_preparing_unused_packages(tmp_path):
    library = tmp_path / "python" / "lib"
    library.mkdir(parents=True)
    code = tmp_path / "zero"
    code.mkdir()
    for name in ("client", "server"):
        (code / name).mkdir()
        (code / name / "__init__.py").touch()
    (code / "client" / "transport.py").touch()
    (code / "server" / "main.py").touch()
    (code / "assembly.py").write_text(
        "import sys\nsys.path.insert(0, " + repr(str(library)) + ")\nimport startup_library\n",
        encoding="utf-8",
    )
    for name in ("startup_library", "unused_library"):
        (library / f"{name}.py").touch()
    build.compile_startup(Path(sys.executable), library, tmp_path)
    cached, = list(tmp_path.rglob("*.pyc"))
    assert cached == Path(importlib.util.cache_from_source(str(library / "startup_library.py")))


def python_archive(tmp_path):
    """A relocatable stand-in with this process's interpreter for the quick gate."""
    root = tmp_path / "distribution"
    python = root / "python/bin/python3"
    python.parent.mkdir(parents=True)
    python.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
    python.chmod(0o755)
    path = tmp_path / "python.tar.gz"
    with tarfile.open(path, "w:gz") as tar:
        tar.add(root / "python", arcname="python")
    return path


@pytest.fixture
def package(tmp_path, monkeypatch):
    archive = python_archive(tmp_path)
    monkeypatch.setattr(build, "python_archive", lambda cache: archive)
    monkeypatch.setattr(build.build, "runtime_layout", lambda engine: (
        engine / "python/bin/python3", engine / "python/lib/site-packages"))
    installed = []
    monkeypatch.setattr(build, "dependencies", lambda *call: installed.append(call))
    monkeypatch.setattr(install_folder, "try_release", lambda folder, version: None)
    monkeypatch.delenv("ZERO_RELEASE_SIGNING_KEY", raising=False)
    key = build.publisher(tmp_path)
    engine = tmp_path / "engine"
    output = tmp_path / "public"

    def create():
        build.assemble(engine, tmp_path, build.pem(key))
        path = build.archive(engine, output)
        build.seal(output, key, [path])
        return path, installed, key
    return create


def test_the_archive_holds_one_release_folder_and_its_sum(package):
    path, installed, key = package()
    version = build.DEFAULT_VERSION
    assert path.name == releases.archive_name(version, build.MACHINE)
    summed = Path(f"{path}.sha256")
    assert summed.read_text() == f"{hashlib.sha256(path.read_bytes()).hexdigest()}  {path.name}\n"
    manifest = path.parent / releases.manifest_name(version, build.MACHINE)
    records = releases.verify(build.pem(key), manifest.read_bytes(), Path(f"{manifest}.sig").read_bytes(),
                              version, build.MACHINE)
    assert records[path.name] == install_folder.digest(path)
    prefix = f"zero-{version}"
    with tarfile.open(path) as tar:
        names = tar.getnames()
        assert not any("/docs/media/" in name for name in names)
        assert tar.extractfile(prefix + "/zero/CHANGELOG.md").read() == (build.ROOT / "CHANGELOG.md").read_bytes()
        command = tar.extractfile(prefix + "/bin/zero").read()
        found = json.loads(tar.extractfile(prefix + "/release.json").read())
        assert {m.uid for m in tar.getmembers()} == {0}
        assert tar.getmember(prefix + "/bin/zero").mode == 0o755
        assert tar.getmember(prefix + "/bin/status").mode == 0o755
    assert {name.split("/")[0] for name in names} == {prefix}
    assert not any("__pycache__" in name for name in names)
    for name in ("python/bin/python3", "zero/apps/cli/main.py",
                 "zero/requirements.txt", "bin/zero", "release.json"):
        assert f"{prefix}/{name}" in names
    assert command == (build.ROOT / "operating_system/linux/launcher.sh").read_bytes()
    assert found["version"] == version and found["machine"] == build.MACHINE
    assert found["source"] == build.SOURCE and found["python"] == build.PYTHON + "t"
    assert found["public_key"] == build.pem(key)
    (python, site), = installed
    assert python.name == "python3" and site.name == "site-packages"


def test_a_python_other_than_the_tests_is_refused(package, tmp_path, monkeypatch):
    monkeypatch.setattr(build, "PYTHON", "other")
    with pytest.raises(build.BuildError, match="the tests ran on"):
        package()
    assert not (tmp_path / "public").exists()


def test_a_release_that_does_not_run_is_never_written(package, tmp_path, monkeypatch):
    monkeypatch.setattr(install_folder, "try_release", lambda folder, version: "GIL enabled")
    with pytest.raises(build.BuildError, match="didn't run"):
        package()
    assert not (tmp_path / "public").exists()


def test_an_engine_that_mutates_on_import_is_never_published(package, tmp_path, monkeypatch):
    def probe(folder, version):
        (folder / "unwanted.pyc").write_bytes(b"cache")

    monkeypatch.setattr(install_folder, "try_release", probe)
    with pytest.raises(build.BuildError, match="unwanted.pyc"):
        package()
    assert not (tmp_path / "public").exists()


def test_the_release_page_needs_its_files(tmp_path):
    clone = tmp_path / "release/zero"
    clone.mkdir(parents=True)
    key = tmp_path / "trusted.pem"
    key.write_text("trusted")
    expected = release.parity.working_files(build.ROOT, "sha1")
    with pytest.raises(release.ReleaseError, match="aren't there"):
        release.release_files(clone, "0.8.0", build.ROOT, expected, "sha1", key)
    with pytest.raises(release.ReleaseError, match="trusted"):
        release.release_files(clone, "0.8.0", build.ROOT, expected, "sha1", None)
    folder = release.archive_folder(clone, "0.8.0")
    bundled = folder / "zero-x86_64-linux/publisher.pem"
    bundled.parent.mkdir(parents=True)
    bundled.write_bytes(key.read_bytes())
    alias = tmp_path / "apparently-independent.pem"
    alias.symlink_to(bundled)
    with pytest.raises(release.ReleaseError, match="independently"):
        release.release_files(clone, "0.8.0", build.ROOT, expected, "sha1", alias)


@pytest.mark.parametrize("target", ["aarch64-macos", "x86_64-windows", "x86_64-linux"])
def test_the_pinned_python_is_free_threaded_and_summed(tmp_path, target, monkeypatch):
    pinned = build.TARGETS[target]
    assert len(pinned["sha256"]) == 64
    assert pinned["triple"].startswith(target.split("-")[0])

    def inspect(url, timeout):
        assert url.startswith("https://github.com/astral-sh/python-build-standalone/releases/")
        assert "freethreaded" in url and "3.14.10" in url
        return io.BytesIO(b"other")

    monkeypatch.setattr(build.urllib.request, "urlopen", inspect)
    with pytest.raises(build.BuildError, match="Wrong SHA-256"):
        build.python_archive(tmp_path, pinned)
    installed = []
    monkeypatch.setattr(build, "MACHINE", target)
    monkeypatch.setattr(build, "TARGET", pinned)
    monkeypatch.setattr(build, "windows_sdk", lambda site: None)
    monkeypatch.setattr(build.subprocess, "run", lambda args, check: installed.append(args))
    engine = tmp_path / "python"
    build.dependencies(engine, tmp_path / "site")
    install, check = installed
    assert install[:3] == ["uv", "pip", "install"] and {"--no-build", "--require-hashes"} <= set(install)
    assert str(engine) in install and pinned["wheels"] in install
    lock = Path(install[-1])
    assert lock.name == target + ".lock"
    assert ("tzdata==" in lock.read_text()) == target.endswith("windows")
    assert check == ["uv", "pip", "check", "--python", str(engine)]
