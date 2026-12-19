"""Build a single host-native generation for the command archive and Desktop.

Run in an empty scratch directory. Only the public/ folder is an artifact.
Branch builds generate a disposable publisher for the installed mirror proofs.
A public release requires an independently provisioned release signing key.
"""

import argparse
import ast
import base64
import csv
import hashlib
import io
import json
import os
from pathlib import Path
import py_compile
import shutil
import subprocess
import sys
import tarfile
import urllib.request

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa


ROOT = Path(__file__).resolve().parent
if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))

from installation import install_folder, releases
from operating_system import build, installation
from paths import home_formats, write_whole
from protocol import version


PYTHON = "3.14.10"
REVISION = "20261026"
ARCHIVES = "https://github.com/astral-sh/python-build-standalone/releases/download"
TARGETS = json.loads((ROOT / "packaging/targets.json").read_text(encoding="utf-8"))
SOURCE = "https://github.com/jody0731/zero"
SDK_WINDOWS = "98e87c776a14cf326e63f8da007119156d3ad643ae7fbf27e9b6e6ef1dc534bf"
DEFAULT_VERSION = version.release(ROOT)
MACHINE = releases.machine()
TARGET = TARGETS[MACHINE]


class BuildError(Exception):
    pass


def python_archive(cache, target=TARGET):
    name = (f"cpython-{PYTHON}+{REVISION}-{target['triple']}"
            "-freethreaded-install_only_stripped.tar.gz")
    cache.mkdir(parents=True, exist_ok=True)
    archive = cache / name
    if not archive.exists():
        url = f"{ARCHIVES}/{REVISION}/" + name.replace("+", "%2B")
        with urllib.request.urlopen(url, timeout=120) as source:
            write_whole(archive, iter(lambda: source.read(1024 * 1024), b""))
    if install_folder.digest(archive) != target["sha256"]:
        raise BuildError(f"Wrong SHA-256 for {archive.name}.")
    return archive


def windows_sdk(site):
    """Ship the SDK's wire transports without a second native process manager.

    The SDK imports pywin32 eagerly even for HTTP clients. Its job object
    extension has no cp314t wheel. ZERO's own stdio adapter owns every
    process. Keep the SDK's optional process API explicit and fail before
    creating a child if someone tries to use it in this distribution.
    """
    module = site / "mcp/os/win32/utilities.py"
    if install_folder.digest(module) != SDK_WINDOWS:
        raise BuildError("Review MCP's Windows stdio imports before changing the wheel lock.")
    text = module.read_text(encoding="utf-8")
    text = text.replace("import logging", "import importlib.util\nimport logging", 1)
    text = text.replace('if sys.platform == "win32":',
                        'if sys.platform == "win32" and importlib.util.find_spec("pywintypes"):', 1)
    create = next(item for item in ast.parse(text).body
                  if getattr(item, "name", None) == "create_windows_process")
    lines = text.splitlines(True)
    lines.insert(create.body[1].lineno - 1, '    if win32job is None:\n'
                 '        raise RuntimeError("SDK-owned stdio requires pywin32.")\n')
    write_whole(module, "".join(lines))
    info = site / "mcp-2.3.0.dist-info"
    metadata = info / "METADATA"
    requirement = "Requires-Dist: pywin32>=311; sys_platform == 'win32'"
    contents = metadata.read_text(encoding="utf-8")
    if contents.count(requirement) != 1:
        raise BuildError("Unexpected MCP distribution metadata.")
    write_whole(metadata, contents.replace(requirement, "Provides-Extra: sdk-stdio\n"
                                          + requirement + " and extra == 'sdk-stdio'"))
    record = info / "RECORD"
    updated = io.StringIO()
    writer = csv.writer(updated)
    for row in csv.reader(record.read_text(encoding="utf-8").splitlines()):
        path = site / row[0]
        if path in (metadata, module):
            checksum = bytes.fromhex(install_folder.digest(path))
            row[1:] = ["sha256=" + base64.urlsafe_b64encode(checksum).decode().rstrip("="),
                       str(path.stat().st_size)]
        writer.writerow(row)
    write_whole(record, updated.getvalue())


def dependencies(python, site):
    """No source builds, unpinned transitive resolutions or absolute console scripts."""
    lock = ROOT / "packaging/wheels" / (MACHINE + ".lock")
    subprocess.run(["uv", "pip", "install", "--python", str(python), "--target", str(site),
                    "--python-platform", TARGET["wheels"], "--no-build", "--require-hashes",
                    "--no-deps", "--no-compile-bytecode", "--link-mode", "copy", "-r", str(lock)],
                   check=True)
    for name in ("Scripts", "bin"):
        if (site / name).is_dir():
            shutil.rmtree(site / name)
    if MACHINE == "x86_64-windows":
        windows_sdk(site)
    subprocess.run(["uv", "pip", "check", "--python", str(python)], check=True)


def publisher(work):
    path = work / "candidate.key"
    value = os.environ.get("ZERO_RELEASE_SIGNING_KEY")
    if value or path.is_file():
        data = value.encode("ascii") if value else path.read_bytes()
        key = serialization.load_pem_private_key(data, password=None)
    else:
        key = rsa.generate_private_key(public_exponent=65537, key_size=3072)
        data = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                 serialization.NoEncryption())
        write_whole(path, data, 0o600)
    if (not isinstance(key, rsa.RSAPrivateKey) or key.key_size < 2048
            or key.public_key().public_numbers().e != 65537):
        raise BuildError("Expected an RSA publisher key of at least 2048 bits with exponent 65537.")
    return key


def pem(key):
    return key.public_key().public_bytes(serialization.Encoding.PEM,
                                          serialization.PublicFormat.SubjectPublicKeyInfo).decode("ascii")


def native_python(python):
    output = subprocess.check_output(
        [str(python), "-I", "-B", "-X", "utf8", "-c",
         "import sys, json, sysconfig; print(json.dumps([sys.version.split()[0], "
         "sysconfig.get_config_var('Py_GIL_DISABLED'), sys._is_gil_enabled()]))"], text=True,
    )
    if json.loads(output) != [PYTHON, 1, False]:
        raise BuildError("The runtime differs from the free-threaded Python the tests ran on.")


def compile_startup(python, library, engine):
    """Precompile only libraries loaded on the way to a working local server.

    The stripped distribution omits bytecode. Use checked hashes because the
    archive normalizes times and installations run read-only on all three OSes.
    Keep the application tree byte-identical to its source manifest.
    """
    paths = subprocess.check_output([
        str(python), "-IB", "-X", "utf8", "-c",
        "import sys, json, hashlib\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "from client import transport\n"
        "import server.main, assembly\n"
        "print(json.dumps([getattr(m, '__file__', None) for m in list(sys.modules.values())]))",
        str(engine / "zero"),
    ])
    library = library.resolve()
    for name in sorted(set(filter(None, json.loads(paths)))):
        source = Path(name).resolve()
        if source.suffix == ".py" and source.is_relative_to(library):
            py_compile.compile(
                str(source), dfile=source.relative_to(library).as_posix(), doraise=True,
                invalidation_mode=py_compile.PycInvalidationMode.CHECKED_HASH,
            )


def assemble(engine, cache, public_key):
    """One immutable payload. No executable refers to a build-machine path."""
    engine.mkdir()
    with tarfile.open(python_archive(cache), "r:gz") as source:
        source.extractall(engine, filter="data")
    build.launcher(ROOT, engine, version.PROTOCOL)
    python, site = build.runtime_layout(engine)
    native_python(python)
    dependencies(python, site)
    for relative in version.engine_files(ROOT):
        target = engine / "zero" / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / relative, target)
        if target.suffix == ".py":
            compile(target.read_bytes(), relative.as_posix(), "exec")
    compile_startup(python, site.parent, engine)
    before = {}
    info = {
        "version": DEFAULT_VERSION, "machine": MACHINE, "source": SOURCE, "python": PYTHON + "t",
        "public_key": public_key, "protocol": version.PROTOCOL, "oldest": version.OLDEST,
        "features": list(version.REQUIRED_FEATURES), "formats": home_formats(),
        "tracks": install_folder.TRACKS, "shell_revision": shell_revision(ROOT),
        "payload": install_folder.content_hash(engine, inventory=before),
    }
    write_whole(engine / "release.json", json.dumps(info, sort_keys=True) + "\n")
    problem = install_folder.try_release(engine, DEFAULT_VERSION)
    if problem:
        raise BuildError(f"Engine didn't run: {problem}")
    after = {}
    install_folder.content_hash(engine, inventory=after)
    if before != after:
        changed = sorted(n for n in before.keys() | after.keys() if before.get(n) != after.get(n))
        raise BuildError(f"Engine mutated during cold launch ({len(changed)} files): {changed[:8]}")
    print("Verified engine", MACHINE, info["python"], "GIL=False", info["payload"], flush=True)


def archive(engine, output, release=DEFAULT_VERSION):
    def normalize(info):
        info.uid = info.gid = info.mtime = 0
        info.uname = info.gname = ""
        if info.isfile():
            info.mode = 0o755 if info.name.endswith(("/bin/zero", "/bin/status", "/bin/python3")) else 0o644
        return info

    output.mkdir(parents=True, exist_ok=True)
    path = output / releases.archive_name(release)
    with tarfile.open(path, "w:gz", compresslevel=8) as stream:
        stream.add(engine, f"zero-{release}", filter=normalize)
    print(f"Command archive {path.name}: {path.stat().st_size / 2**20:.2f} MiB", flush=True)
    return path


def installer(root, filename, public_key):
    if filename == "install.sh":
        token, replacement = "@ZERO_PUBLISHER_PEM@", public_key.rstrip()
    else:
        key = serialization.load_pem_public_key(public_key.encode("ascii"))
        number = key.public_numbers().n
        token = "@ZERO_PUBLISHER_MODULUS@"
        replacement = base64.b64encode(number.to_bytes((number.bit_length() + 7) // 8)).decode()
    template = (root / filename).read_text(encoding="utf-8")
    if template.count(token) != 1:
        raise BuildError("The installer verification pin is missing.")
    return template.replace(token, replacement).encode()


def shell_revision(root):
    """A release number alone, or a changed engine, doesn't replace a native shell."""
    digest = hashlib.sha256()
    for relative in version.shipped_files(root):
        name = relative.as_posix()
        if (not name.startswith(("apps/desktop/", "packaging/")) and name not in (
                "apps/web_ui/comet.css", "apps/web_ui/favicon-dark-still.svg",
                "apps/web_ui/favicon-light-still.svg", "operating_system/workbench.js",
                "operating_system/desktop_update.js")) or name.startswith("packaging/wheels/"):
            continue
        data = (root / relative).read_bytes()
        if name in ("apps/desktop/package.json", "apps/desktop/package-lock.json"):
            package = json.loads(data)
            package.pop("version", None)
            package.get("packages", {}).get("", {}).pop("version", None)
            data = json.dumps(package, sort_keys=True).encode()
        digest.update(name.encode() + b"\0" + data + b"\0")
    return digest.hexdigest()


def desktop_files(packages):
    """Bind the native updater's SHA-512 and byte count to the signed release."""
    inventory = {}
    for package in packages:
        with package.open("rb") as stream:
            checksum = hashlib.file_digest(stream, "sha512").digest()
        inventory[package.name] = dict(sha512=base64.b64encode(checksum).decode("ascii"),
                                       size=package.stat().st_size)
    return inventory


def repository_hash(root):
    """Bind build inputs (including shell and workflow) to the signed product."""
    digest = hashlib.sha256()
    for relative in version.shipped_files(root):
        path = root / relative
        if relative.parts[0] == ".github" and root.parts[-3:] == ("agents", "zero", "src"):
            path = root.parents[2] / relative
        digest.update(relative.as_posix().encode("utf-8") + b"\0"
                      + bytes.fromhex(install_folder.digest(path)))
    return digest.hexdigest()


def seal(output, key, files, release=DEFAULT_VERSION):
    """Authenticate exact filenames, target, version and SHA-256 values."""
    filename = "install.ps1" if MACHINE == "x86_64-windows" else "install.sh"
    write_whole(output / filename, installer(ROOT, filename, pem(key)), 0o755)
    name = releases.manifest_name(release, MACHINE)
    write_whole(output / (name + ".pem"), pem(key))
    lines = [f"ZERO {release} {MACHINE}\n"]
    for artifact in sorted([*files, output / filename]):
        entry = f"{install_folder.digest(artifact)}  {artifact.name}\n"
        lines.append(entry)
        write_whole(output / (artifact.name + ".sha256"), entry)
    data = "".join(lines).encode("ascii")
    signature = key.sign(data, padding.PKCS1v15(), hashes.SHA256())
    write_whole(output / name, data)
    write_whole(output / (name + ".sig"), signature)
    releases.verify(pem(key), data, signature, release, MACHINE)
    print("Manifest SHA-256", hashlib.sha256(data).hexdigest(), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("engine", "seal"))
    parser.add_argument("--work", required=True, type=Path)
    parser.add_argument("--cache", type=Path)
    args = parser.parse_args()
    work = args.work.resolve()
    work.mkdir(parents=True, exist_ok=True)
    output = work / "public"
    engine = work / "engine"
    key = publisher(work)
    if args.action == "engine":
        assemble(engine, args.cache or work / "cache", pem(key))
        archive(engine, output)
    else:
        info = install_folder.verify_tree(engine, DEFAULT_VERSION, pem(key))
        name = f"zero-{DEFAULT_VERSION}-{MACHINE}"
        artifacts = [output / releases.archive_name(DEFAULT_VERSION)]
        packages = [f"{name}.{suffix}" for suffix in TARGET[install_folder.DESKTOP]]
        if MACHINE == "aarch64-macos" and (work / install_folder.DESKTOP / (name + ".zip")).exists():
            packages.extend([name + ".zip", "latest-mac.yml"])
        for filename in packages:
            target = output / filename
            shutil.copyfile(work / install_folder.DESKTOP / target.name, target)
            if target.suffix == ".AppImage":
                target.chmod(0o755)
            artifacts.append(target)
        metadata = output / (name + ".json")
        write_whole(metadata, json.dumps({"engine": info, install_folder.DESKTOP: DEFAULT_VERSION,
                                         "shell_revision": info["shell_revision"],
                                         "packages": desktop_files(artifacts[1:]),
                                         "repository": repository_hash(ROOT),
                                         "notes": (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")}) + "\n")
        seal(output, key, [*artifacts, metadata])


if __name__ == "__main__":
    main()
