"""Match release application files to the registered development checkout."""

import hashlib
import json
import os
import stat
import subprocess
import tarfile
import tempfile
from pathlib import Path, PurePosixPath

import build_release
from installation import install_folder, releases

from protocol.version import development_only, engine_files, shipped_files


WORKFLOW = ".github/workflows/release.yml"
LOCAL_DIRECTORIES = {".git", ".venv", ".python", "node_modules", ".pytest_cache", "__pycache__"}


def source_paths(root, *, include_development=False):
    """Walk the actual source, including unregistered files and excluding local tools."""
    for folder, directories, names in os.walk(root):
        here = Path(folder).relative_to(root)
        directories[:] = [name for name in directories if name not in LOCAL_DIRECTORIES
                          and (include_development or not development_only(here / name))]
        for name in names:
            relative = here / name
            # A linked worktree has a .git file instead of a directory.
            if relative == Path(".git"):
                continue
            if include_development or not development_only(relative):
                yield relative


def tree_ref(ref, subdir):
    return ref if Path(subdir) == Path(".") else f"{ref}:{Path(subdir).as_posix()}"


class ReleaseError(Exception):
    pass


def require_match(expected, actual, label):
    missing = expected.keys() - actual.keys()
    extra = actual.keys() - expected.keys()
    changed = {p for p in expected.keys() & actual.keys() if expected[p] != actual[p]}
    differences = [f"{kind}: {path}" for kind, paths in (
        ("missing", missing), ("extra", extra), ("changed", changed)
    ) for path in sorted(paths)]
    if differences:
        raise ReleaseError(f"{label} differs from development:\n"
                           + "\n".join(differences))


def blob(data, executable, algorithm):
    header = f"blob {len(data)}\0".encode()
    digest = hashlib.new(algorithm, header + data).hexdigest()
    return ("100755" if executable else "100644", digest)


def working_files(root, algorithm):
    found = {}
    try:
        registered = {path.as_posix() for path in shipped_files(root)}
    except (ValueError, OSError) as error:
        raise ReleaseError(str(error)) from error
    for relative in source_paths(root):
        if relative.as_posix() not in registered:
            raise ReleaseError(f"Unregistered file in shipping source: {relative}")
    for name in sorted(registered):
        relative = Path(name)
        path = root / relative
        if not path.exists():
            raise ReleaseError(f"Shipping manifest missing: {relative}")
        mode = path.lstat().st_mode
        if not stat.S_ISREG(mode):
            raise ReleaseError(f"Expected a regular application file: {relative}")
        found[relative.as_posix()] = blob(path.read_bytes(), mode & 0o111, algorithm)
    return found


def engine(root, repository):
    return {p.as_posix(): repository[p.as_posix()] for p in engine_files(root)}


def committed_files(repo, ref):
    raw = subprocess.check_output(["git", "-C", str(repo), "ls-tree", "-rz", ref])
    found = {}
    for record in raw.split(b"\0"):
        if record:
            metadata, name = record.split(b"\t", 1)
            mode, _, digest = metadata.decode().split()
            found[os.fsdecode(name)] = (mode, digest)
    return found


def archive_files(archive, version, algorithm, descriptor):
    """Verify every member, including launchers and bundled Python, before promotion."""
    root = f"zero-{version}"
    found = {}
    entries = set()
    digests = {}
    with tarfile.open(archive, "r|gz") as tar:
        for entry in tar:
            path = PurePosixPath(entry.name)
            if (path.parts[:1] != (root,) or path.as_posix() != entry.name or path in entries
                    or ".." in path.parts or "\\" in entry.name or ":" in entry.name):
                raise ReleaseError(f"Invalid or duplicate path in archive: {entry.name}")
            entries.add(path)
            if entry.isdir():
                continue
            if not entry.isreg() or len(path.parts) < 2:
                raise ReleaseError(f"Invalid release file: {path}")
            name = path.relative_to(root).as_posix()
            with tar.extractfile(entry) as stream:
                if name == "release.json":
                    if json.loads(stream.read()) != descriptor:
                        raise ReleaseError("Command and Desktop engine descriptors differ.")
                elif name.startswith("zero/"):
                    data = stream.read()
                    found[name[5:]] = blob(data, entry.mode & 0o111, algorithm)
                    digests[name] = hashlib.sha256(data).digest()
                elif name.startswith(("python/", "bin/")):
                    digests[name] = hashlib.file_digest(stream, "sha256").digest()
                else:
                    raise ReleaseError(f"Unexpected archive member: {path}")
    windows = descriptor["machine"] == "x86_64-windows"
    required = {"bin/zero.exe", "python/python.exe"} if windows else {"bin/zero", "python/bin/python3"}
    if descriptor["machine"] == "x86_64-linux":
        required.add("bin/status")
    if PurePosixPath(root, "release.json") not in entries or not required.issubset(digests):
        raise ReleaseError("Missing release descriptor, launcher or runtime.")
    digest = hashlib.sha256()
    for name in sorted(digests):
        digest.update(name.encode("utf-8") + b"\0" + digests[name])
    if descriptor["payload"] != digest.hexdigest():
        raise ReleaseError("The archive and Desktop payloads differ.")
    return found


def verify_inventory(folder, root, expected, algorithm, version, target, publisher):
    """An exact signed delivery set. Its trust anchor comes from outside the download."""
    name = releases.manifest_name(version, target)
    manifest = folder / name
    signature = folder / (name + ".sig")
    key = folder / (name + ".pem")
    if not publisher or key.read_bytes() != publisher.encode("ascii"):
        raise ReleaseError("Candidate publisher differs from the trusted release key.")
    try:
        files = releases.verify(publisher, manifest.read_bytes(), signature.read_bytes(), version, target)
    except releases.ReleaseError as error:
        raise ReleaseError(str(error)) from error
    stem = f"zero-{version}-{target}."
    archive = releases.archive_name(version, target)
    installer = "install.ps1" if target == "x86_64-windows" else "install.sh"
    desktop = {stem + suffix for suffix in build_release.TARGETS[target]["desktop"]}
    if target == "aarch64-macos" and stem + "zip" in files:
        desktop.update([stem + "zip", "latest-mac.yml"])
    if set(files) != {installer, archive, stem + "json", *desktop}:
        raise ReleaseError(f"Unexpected signed release inventory for {target}.")
    upload = [manifest, signature, key]
    for filename, digest in files.items():
        file = folder / filename
        checksum = folder / (filename + ".sha256")
        if (not file.stat().st_size or install_folder.digest(file) != digest
                or checksum.read_bytes() != f"{digest}  {filename}\n".encode()):
            raise ReleaseError(f"The release checksum differs for {filename}.")
        upload.extend([file, checksum])
    if any(path.is_symlink() or not path.is_file() for path in upload):
        raise ReleaseError("Expected regular release files.")
    if (folder / installer).read_bytes() != build_release.installer(root, installer, publisher):
        raise ReleaseError("The signed installer differs from development.")
    metadata = json.loads((folder / (stem + "json")).read_bytes())
    info = metadata.get("engine")
    if (not isinstance(info, dict) or info.get("version") != version or info.get("machine") != target
            or info.get("formats") != build_release.home_formats()
            or info.get("protocol") != build_release.version.PROTOCOL
            or info.get("oldest") != build_release.version.OLDEST
            or info.get("features") != list(build_release.version.REQUIRED_FEATURES)
            or info.get("tracks") != install_folder.TRACKS
            or info.get("source") != build_release.SOURCE or info.get("public_key") != publisher
            or info.get("python") != build_release.PYTHON + "t" or not info.get("payload")
            or metadata.get("desktop") != version
            or metadata.get("shell_revision") != build_release.shell_revision(root)
            or info.get("shell_revision") != metadata["shell_revision"]
            or metadata.get("packages") != build_release.desktop_files(folder / name for name in desktop)
            or metadata.get("repository") != build_release.repository_hash(root)
            or metadata.get("notes") != (root / "CHANGELOG.md").read_text(encoding="utf-8")):
        raise ReleaseError(f"Candidate metadata differs from development for {target}.")
    require_match(expected, archive_files(folder / archive, version, algorithm, info), "Release archive")
    return upload, info, {name: files[name] for name in desktop if not name.endswith(".yml")}


def embedded_engine(package, scratch):
    """Inspect signed containers without launching their installers."""
    def unpack(archive, pattern):
        subprocess.run(["7z", "x", "-bd", "-aou", str(archive), pattern], cwd=scratch,
                       check=True, capture_output=True, timeout=180)

    if package.suffix == ".deb":
        subprocess.run(["dpkg-deb", "-x", str(package), str(scratch)],
                       check=True, capture_output=True, timeout=180)
        pattern = "opt/*/resources/engine"
    else:
        if package.suffix == ".exe":
            payload = "$PLUGINSDIR/app-64.7z"
            unpack(package, payload)
            package = scratch / payload
        pattern = {
            ".dmg": "*/ZERO.app/Contents/Resources/engine",
            ".zip": "ZERO.app/Contents/Resources/engine",
            ".7z": "resources/engine",
            ".AppImage": "resources/engine",
        }[package.suffix]
        unpack(package, pattern + "/*")
    engines = list(scratch.glob(pattern))
    if len(engines) != 1 or engines[0].resolve() != engines[0] or not engines[0].is_dir():
        raise ReleaseError("Expected exactly one embedded Desktop engine.")
    return engines[0]


def verify_desktop(package, checksum, descriptor):
    """Bind a fresh read of the complete payload to this signed package."""
    with tempfile.TemporaryDirectory(prefix="zero-promotion-") as temp:
        try:
            engine = embedded_engine(package.resolve(), Path(temp).resolve())
            if (install_folder.release_file(engine) != descriptor
                    or install_folder.content_hash(engine) != descriptor["payload"]
                    or install_folder.digest(package) != checksum):
                raise ReleaseError(f"Embedded Desktop engine mismatch in {package.name}.")
        except (OSError, subprocess.SubprocessError, install_folder.InstallError) as exc:
            raise ReleaseError(f"Cannot verify embedded Desktop engine in {package.name}: {exc}") from exc


def verify_candidate(folder, root, expected, algorithm, version, target, publisher):
    upload, descriptor, packages = verify_inventory(folder, root, expected, algorithm, version, target, publisher)
    for name, checksum in packages.items():
        verify_desktop(folder / name, checksum, descriptor)
    return upload


def candidates(folder, root, expected, algorithm, version, publisher):
    """All three artifacts as produced by gh run download, sharing one publisher."""
    upload = {}
    for target in build_release.TARGETS:
        target_folder = folder.resolve() / ("zero-" + target)
        if not target_folder.is_dir():
            raise ReleaseError(f"The release files aren't there: {target_folder}")
        for path in verify_candidate(target_folder, root, expected, algorithm, version, target, publisher):
            if path.name in upload and install_folder.digest(upload[path.name]) != install_folder.digest(path):
                raise ReleaseError(f"Conflicting release files for {path.name}.")
            upload[path.name] = path
    return list(upload.values())


def source_files(repo, subdir, algorithm):
    expected = working_files(repo / subdir, algorithm)
    committed = committed_files(repo, tree_ref("HEAD", subdir))
    committed = {p: value for p, value in committed.items()
                 if not development_only(p)}
    require_match(expected, committed, "Committed source")
    return expected
