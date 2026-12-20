"""Rehearse a minimal CI export against a disposable local Git remote."""

import io
import os
from pathlib import Path
import subprocess

from dev import release, release_parity as parity
from dev.release_parity import ReleaseError


BRANCH = "refs/heads/dev"
SOURCE = Path(".")
NATIVE = ".github/workflows/zero-native.yml"
RUNNER = "dev/test-native"
# Extra imports of the installed proofs and native runner. The rest of dev/
# includes private test cases and fixtures for testing the release scrub.
SUPPORT = (
    "dev/__init__.py", "dev/desktop.cjs", "dev/release_parity.py", "dev/releases_stand_in.py",
    "dev/stress/__init__.py", "dev/stress/model_server.py", "dev/stress/stats.py",
    "dev/tests/model/fake_server.py", "dev/engine_fixture.py",
)


def inventory(repo, revision):
    shipping = parity.source_files(repo, SOURCE, "sha1")
    paths = set(shipping)
    paths.update((NATIVE, RUNNER, *SUPPORT))
    committed = parity.committed_files(repo, revision)
    for folder in ("dev/native", "dev/installed"):
        prefix = folder + "/"
        for path in committed:
            if path.startswith(prefix):
                if Path(path).suffix not in (".py", ".cjs"):
                    raise ReleaseError("Unexpected proof file type. Review the CI inventory.")
                paths.add(path)
    for name in ("dev/native/build.py", "dev/installed/proof.py", "dev/installed/upgrade.py"):
        if name not in paths:
            raise ReleaseError(f"Missing {name}")
    if set(shipping) & {NATIVE, "dev/test-native"} or any(p.startswith("dev/") for p in shipping):
        raise ReleaseError("CI-only inputs in shipping manifest.")
    if {name for name in paths if name.startswith(".github/")} != {parity.WORKFLOW, NATIVE}:
        raise ReleaseError("Unexpected workflow inventory.")
    try:
        return {name: committed[name] for name in sorted(paths)}
    except KeyError as error:
        raise ReleaseError("An input is missing from the commit.") from error


def git(folder, *args):
    # The orphan repository has its own index, object database and refs.
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0")
    for role in ("AUTHOR", "COMMITTER"):
        env[f"GIT_{role}_NAME"] = "Tester"
        env[f"GIT_{role}_EMAIL"] = "tester@example.invalid"
    return subprocess.check_output(["git", "-C", str(folder), *args], env=env, text=True).strip()


def stage(repo, folder, revision):
    entries = inventory(repo, revision)
    git(folder, "init", "-q", "--template=", "--initial-branch=dev", "--object-format=sha1")
    expected = {}
    for name, (mode, digest) in entries.items():
        source = repo / name
        if (mode not in ("100644", "100755") or source.resolve() != source
                or not source.is_file() or ".git" in Path(name).parts):
            raise ReleaseError("Only regular files from the committed source can be staged.")
        dest = folder / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(source.read_bytes())
        dest.chmod(int(mode, 8) & 0o777)
        expected[name] = mode, digest
    git(folder, "add", "--force", "--all", ".")
    tree = git(folder, "write-tree")
    parity.require_match(expected, parity.committed_files(folder, tree), "Staged CI snapshot")
    return tree, expected


def verify(repo, folder, tree, expected):
    """Read the actual staged blobs, bound to the immutable tree used for the commit."""
    parity.require_match(expected, parity.committed_files(folder, tree), "CI tree")
    names = release.local_names(repo)
    secrets = release.secrets()
    objects = "".join(f"{digest}\n" for _, digest in expected.values()).encode("ascii")
    blobs = io.BytesIO(subprocess.check_output(["git", "-C", str(folder), "cat-file", "--batch"],
                                               input=objects))
    for i, (name, (mode, digest)) in enumerate(expected.items(), 1):
        oid, kind, size = blobs.readline().split()
        if oid.decode("ascii") != digest or kind != b"blob":
            raise ReleaseError("Expected a regular staged blob.")
        data = blobs.read(int(size))
        if blobs.read(1) != b"\n" or parity.blob(data, mode == "100755", "sha1") != (mode, digest):
            raise ReleaseError("Staged file changed during inspection.")
        if next(release.findings(name, data, names, secrets), None):
            raise ReleaseError(f"File {i} of {len(expected)}. Local name or key in the public snapshot.")
    if blobs.read(1):
        raise ReleaseError("Unexpected data after the staged snapshot.")


def check_remote(folder, remote, baseline, commit=None):
    rows = git(folder, "ls-remote", str(remote), "refs/heads/main", BRANCH).splitlines()
    refs = {name: value for value, name in (row.split() for row in rows)}
    if refs.get("refs/heads/main") != baseline:
        raise ReleaseError("Public main differs from the pre-release baseline.")
    if commit and refs.get(BRANCH) != commit:
        raise ReleaseError("The public CI ref differs from the checked snapshot.")


def sync(repo, folder, remote, baseline, *, push):
    assert remote.is_dir() and remote.parent == folder.parent == repo.parent
    if (release.git(repo, "symbolic-ref", "HEAD") != BRANCH
            or release.git(repo, "status", "--porcelain", "--untracked-files=all")):
        raise ReleaseError("Start from a clean dev checkout.")
    revision = release.git(repo, "rev-parse", "HEAD")
    tree, expected = stage(repo, folder, revision)
    verify(repo, folder, tree, expected)
    print(f"Checked {len(expected)} files at {revision}. Tree {tree}.", flush=True)
    if not push:
        return
    check_remote(folder, remote, baseline)
    commit = git(folder, "commit-tree", tree, "-m", f"CI snapshot for dev ({revision[:8]})")
    git(folder, "update-ref", BRANCH, commit)
    if (git(folder, "rev-list", "--parents", "HEAD") != commit
            or git(folder, "rev-parse", "HEAD^{tree}") != tree):
        raise ReleaseError("Expected a single root commit with the checked tree.")
    verify(repo, folder, tree, expected)
    if release.git(repo, "rev-parse", "HEAD") != revision:
        raise ReleaseError("The source revision changed during sync.")
    git(folder, "push", "--no-follow-tags", "--recurse-submodules=no", str(remote), f"+HEAD:{BRANCH}")
    check_remote(folder, remote, baseline, commit)
