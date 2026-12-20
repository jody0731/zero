"""Prepare and publish an exact shipping tag and its native candidate sets.

Run dev/release.py from the registered development checkout. Download the
three workflow artifacts to release/archives/zero/VERSION/ and specify a
trusted publisher PEM with --publisher. The release job verifies the clean
source, exported tag tree, signed command and Desktop inventories and the
engine bytes of each target before tagging, then again before --push.
Only --push publishes the checked commit, tag and assets.
"""

import argparse
import getpass
import io
import os
import re
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

if __name__ == "__main__":
    # Run as a script: ZERO's folder in place of dev/
    sys.path[0] = str(Path(__file__).resolve().parents[1])

from custody import CustodyError, CustodyStore
# What ships, one rule for the export and the build's hash
from protocol.version import development_only, ships
from installation import releases  # noqa: E402
import build_release
from dev import lab, release_parity as parity
from dev.release_parity import ReleaseError  # noqa: E402

HERE = Path(__file__).resolve().parents[1]
OTHER_KEYS = re.compile(
    r"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----|\b(?:gh[oprsu]_[A-Za-z0-9]{25,}|"
    r"github_pat_[A-Za-z0-9_]{40,}|AIza[0-9A-Za-z_-]{34,}|xox[baprs]-[A-Za-z0-9-]{20,})"
)
KEY_SHAPE = re.compile(r"\bsk-[A-Za-z0-9_-]{20,}")


def local_names(repo=None):
    """The names no shipping file holds."""
    names = {getpass.getuser(), socket.gethostname()}
    folder = lab.directory()
    if folder is not None:
        path = folder / "scripts/local-names.txt"
        if path.is_file():
            names.update(line.strip() for line in path.read_text(encoding="utf-8").splitlines())
    # The standalone repository shares the public product name.
    if repo is not None and Path(repo).name.casefold() != "zero":
        names.add(Path(repo).name)
    return {name for name in names if len(name) > 2}


def named(line, names):
    """The local name a line holds, or None."""
    for name in names:
        if re.search(rf"\b{re.escape(name)}\b", line, re.IGNORECASE):
            return name
    return None


def git(folder, *args, check=True):
    done = subprocess.run(
        ["git", "-C", str(folder), *args], capture_output=True, text=True,
    )
    if check and done.returncode:
        raise ReleaseError(f"git {' '.join(args)}: {done.stderr.strip()}")
    # Newlines only: a status line starts with a space that means something
    return done.stdout.strip("\n")


def number(tag):
    match = re.fullmatch(r"v(\d+(?:\.\d+)*)", tag)
    return tuple(map(int, match.group(1).split("."))) if match else None


def newest(tags):
    return max((tag for tag in tags if number(tag) is not None), key=number, default=None)


def tag(version):
    if not re.fullmatch(r"\d+(\.\d+)+", version):
        raise ReleaseError(f"a version is dotted numbers, as 0.6.2.2: {version!r}")
    return "v" + version


def version_of(checkpoint, plan):
    """The version a release of `checkpoint` ships as: 0 and its number,
    where the plan (`plan`, a file) has the checkpoint's row."""
    if not re.fullmatch(r"\d+(\.\d+)+", checkpoint):
        raise ReleaseError(f"a checkpoint is dotted numbers, as 7.4.1: "
                           f"{checkpoint!r}")
    number = re.escape(checkpoint)
    published = rf"\[{number} ✅\]\(https://[^\s)]+/releases/tag/v0\.{number}\)"
    row = re.compile(rf"^\| (?:{number} [✅▶☐]|{published}) \|", re.MULTILINE)
    if not row.search(Path(plan).read_text(encoding="utf-8")):
        raise ReleaseError(
            f"no checkpoint {checkpoint} in {plan}: a release takes its "
            f"checkpoint's number, as 7.4.1 for 0.7.4.1")
    return f"0.{checkpoint}"


def uncommitted(repo, subdir):
    """The generation's files that differ from HEAD, untracked ones too."""
    lines = git(repo, "status", "--porcelain", "--untracked-files=all", "--",
                subdir).splitlines()
    return sorted(line[3:] for line in lines)


def development_source(repo, subdir):
    registered = git(repo, "config", "--local", "--get", "zero.releaseSource",
                     check=False)
    if (not registered or Path(registered) != repo
            or git(repo, "symbolic-ref", "-q", "HEAD", check=False)
            != "refs/heads/dev"):
        raise ReleaseError(
            "Releases must run on dev in the registered development checkout. "
            "Set zero.releaseSource in that repository's local Git configuration."
        )
    waiting = uncommitted(repo, subdir)
    if waiting:
        raise ReleaseError("commit these first:\n  " + "\n  ".join(waiting))
    algorithm = git(repo, "rev-parse", "--show-object-format")
    return parity.source_files(repo, subdir, algorithm), algorithm


def verify_release(repo, subdir, clone, version, publisher):
    expected, algorithm = development_source(repo, subdir)
    ref = f"{tag(version)}^{{commit}}"
    if git(clone, "rev-parse", "--verify", ref) != git(clone, "rev-parse", "HEAD"):
        raise ReleaseError("The shipping checkout must be at the release tag.")
    if git(clone, "status", "--porcelain", "--untracked-files=all"):
        raise ReleaseError("The shipping checkout has uncommitted files.")
    # Git repositories may use different object hash algorithms.
    shipping_algorithm = git(clone, "rev-parse", "--show-object-format")
    shipping = (expected if algorithm == shipping_algorithm
                else parity.working_files(repo / subdir, shipping_algorithm))
    parity.require_match(shipping, parity.committed_files(clone, ref), "Shipping tag")
    with tempfile.TemporaryDirectory() as scratch:
        check_export(repo, subdir, Path(scratch) / "tree", version, expected, algorithm)
    return release_files(clone, version, repo / subdir, expected, algorithm, publisher)


def export(repo, subdir, dest, ref="HEAD"):
    """The generation at `ref` into `dest`, less what stays behind."""
    archive = subprocess.run(
        ["git", "-C", str(repo), "archive", "--format=tar", parity.tree_ref(ref, subdir)],
        capture_output=True, check=True,
    ).stdout
    dest.mkdir(parents=True)
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        tar.extractall(dest, filter="data")
    for path in sorted(dest.rglob("*"), reverse=True):
        if not path.exists():
            continue
        relative = path.relative_to(dest)
        if development_only(relative) or path.name == "__pycache__":
            if path.is_dir():
                shutil.rmtree(path)
            else:
                path.unlink()


def check_export(repo, subdir, tree, version, expected, algorithm):
    """Re-evaluate the exact committed inputs at preparation and promotion."""
    export(repo, subdir, tree)
    parity.require_match(expected, parity.working_files(tree, algorithm), "Exported source")
    found = problems(tree, version, local_names(repo), secrets())
    if found:
        raise ReleaseError("the tree can't ship:\n  " + "\n  ".join(found))


def findings(name, data, names, secrets=()):
    """Inspect the path and all bytes, including embedded wide strings."""
    def reason(text):
        # Even a short local server password counts. Match short values
        # as complete tokens so ordinary names containing one do not collide.
        if any(secret in text and (len(secret) >= 8 or re.search(
                rf"(?<![\w-]){re.escape(secret)}(?![\w-])", text)) for secret in secrets):
            return "holds a key"
        if KEY_SHAPE.search(text) or OTHER_KEYS.search(text):
            return "holds something like a key"
        if local := named(text, names):
            return f"names '{local}'"
        return None

    if issue := reason(name):
        yield f"File path {issue}"
        return
    texts = [data.decode("utf-8", "replace")]
    if b"\0" in data or any(not key.isascii() for key in secrets):
        texts.extend(data[start:].decode(codec, "replace")
                     for start in (0, 1) for codec in ("utf-16-le", "utf-16-be"))
    for text in texts:
        if match := reason(text):
            attributed = False
            for n, line in enumerate(text.splitlines(), 1):
                if issue := reason(line):
                    attributed = True
                    yield f"{name}:{n} {issue}"
            if not attributed:
                yield f"{name} {match}"
            return


def problems(tree, version, names=(), secrets=()):
    """What stops the release, one line each; a key is never printed."""
    words = [n for n in names if len(n) > 2]
    registered = set(parity.shipped_files(tree))
    found = []
    for path in sorted(p for p in tree.rglob("*") if p.is_file()):
        relative = path.relative_to(tree)
        issues = list(findings(relative.as_posix(), path.read_bytes(), words, secrets))
        found.extend(issues)
        if relative not in registered and not issues:
            found.append(f"{relative.as_posix()} doesn't ship")
    notes = tree / "CHANGELOG.md"
    text = notes.read_text() if notes.exists() else ""
    newest = re.search(r"(?m)^## (\S+)", text)
    if not re.search(rf"(?m)^## {re.escape(version)}(?=\s|$)", text):
        found.append(f"CHANGELOG.md has no section '## {version}'")
    # ZERO states its version from the newest section (paths.py)
    elif newest.group(1) != version:
        found.append(f"CHANGELOG.md's newest section is '## {newest.group(1)}', "
                     f"not '## {version}'")
    return found


def prepare(folder, origin, identity=None):
    """The release's clone of the shipping repository, made once.
    `identity`: (name, email) for its commits, else git's own settings."""
    if not (folder / ".git").exists():
        folder.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "clone", "-q", origin, str(folder)],
                       capture_output=True, check=True)
        # An empty repository's clone has no branch yet
        if git(folder, "rev-parse", "--verify", "HEAD", check=False) == "":
            git(folder, "symbolic-ref", "HEAD", "refs/heads/main")
    if identity:
        git(folder, "config", "user.name", identity[0])
        git(folder, "config", "user.email", identity[1])


def subject(version):
    """A release's display name (Z.E.R.O., where the name is on show)."""
    return f"Z.E.R.O. {version}"


def notes(changelog, version):
    """The CHANGELOG section of `version`, less its heading: the release's
    notes."""
    sections = re.split(r"(?m)^(?=## )", changelog)
    for section in sections:
        heading, _, body = section.partition("\n")
        if heading.strip() == f"## {version}":
            return body.strip()
    raise ReleaseError(f"CHANGELOG.md has no section '## {version}'")


def publish(tree, folder, version, title):
    """One commit with exactly the tree, and its tag."""
    release = tag(version)
    last = newest(git(folder, "tag", "--list", "v*").split())
    if last and number(release) <= number(last):
        raise ReleaseError(f"{version} isn't newer than the last release, {last}")
    git(folder, "rm", "-rq", "--ignore-unmatch", ".")
    shutil.copytree(tree, folder, dirs_exist_ok=True)
    shipped = sorted(
        p.relative_to(tree).as_posix() for p in tree.rglob("*") if p.is_file()
    )
    # Staged by name: only the checked tree, whatever else lies in the clone
    git(folder, "add", "--", *shipped)
    git(folder, "commit", "-q", "-m", subject(version))
    git(folder, "tag", "-a", release, "-m", f"{subject(version)}: {title}")


def push(folder, version):
    release = tag(version)
    git(folder, "push", "--atomic", "-q", "origin", f"{release}^{{}}:refs/heads/main",
        f"refs/tags/{release}")


def archive_folder(clone, version):
    """Where a release's archive is built: release/archives/<product>/<version>/."""
    clone = Path(clone)
    return clone.parent / "archives" / clone.name / version


def release_files(clone, version, root, expected, algorithm, publisher):
    folder = archive_folder(clone, version)
    if not publisher:
        raise ReleaseError("Specify the trusted release public key with --publisher FILE.")
    key = Path(publisher).resolve()
    if key.is_relative_to(folder.resolve()):
        raise ReleaseError("Choose the trusted publisher independently of the downloaded files.")
    return parity.candidates(folder, root, parity.engine(root, expected), algorithm,
                             version, key.read_text(encoding="ascii"))


def github_release(folder, version, files=()):
    """The release page on GitHub, from what the tag and CHANGELOG say, with
    `files` on it."""
    release = tag(version)
    title = git(folder, "tag", "--list", "--format=%(contents:subject)", release)
    text = notes((folder / "CHANGELOG.md").read_text(), version)
    command = ["gh", "release", "create", release, "--verify-tag", "--title",
               title, "--notes", text, *map(str, files)]
    done = subprocess.run(command, cwd=folder, capture_output=True, text=True)
    if done.returncode:
        raise ReleaseError(f"gh release create: {done.stderr.strip()}")
    return done.stdout.strip()


def secrets():
    """Collect exact credential values for both publication gates or refuse publication."""
    found = set()
    try:
        store = CustodyStore()
        for ref_id in store.entries():
            values = store.get_secret(ref_id) or {}
            found.update(value for value in values.values() if value)
    except (CustodyError, OSError, ValueError):
        raise ReleaseError("Credential inspection failed. Publication stopped.") from None
    return found


def main(argv=None):
    parser = argparse.ArgumentParser(prog="release.py")
    parser.add_argument("checkpoint", help="its row in the plan, as 7.4.1")
    parser.add_argument("--plan", type=Path,
                        help="the plan with the checkpoint's row (defaults to the lab's plan/plan.md)")
    parser.add_argument("--clone", type=Path, required=True)
    parser.add_argument("--origin")
    parser.add_argument("--publisher", type=Path, default=os.environ.get("ZERO_RELEASE_PUBLIC_KEY_FILE"),
                        help="independent public key of the release publisher (PEM)")
    parser.add_argument("--title", help="the release's one line, for its tag")
    parser.add_argument("--push", action="store_true")
    parser.add_argument("--no-tests", action="store_true")
    args = parser.parse_args(argv)
    try:
        plan = args.plan or lab.required() / "plan/plan.md"
        args.version = version_of(args.checkpoint, plan)
        tag(args.version)
        repo = Path(git(HERE, "rev-parse", "--show-toplevel")).resolve()
        subdir = HERE.relative_to(repo).as_posix()
        if args.push:
            files = verify_release(repo, subdir, args.clone, args.version, args.publisher)
            push(args.clone, args.version)
            print(f"Pushed {subject(args.version)} ({tag(args.version)}).")
            print(github_release(args.clone, args.version, files))
            return 0
        if not args.title:
            raise ReleaseError("a release needs its --title")
        expected, algorithm = development_source(repo, subdir)
        if not args.no_tests:
            tests = [sys.executable, "-m", "pytest", "-q", "-p",
                     "no:cacheprovider", "-n", "auto", str(HERE / "dev")]
            with tempfile.TemporaryDirectory(prefix="zero-release-tests-") as work:
                env = dict(os.environ, ZERO_HOME=str(Path(work) / "home"), ONE_HOME=str(Path(work) / "one"),
                           ZERO_CUSTODY_BACKEND="local_file", PYTHONDONTWRITEBYTECODE="1")
                if subprocess.run(tests, cwd=work, env=env).returncode:
                    raise ReleaseError("the tests failed")
        with tempfile.TemporaryDirectory() as scratch:
            tree = Path(scratch) / "tree"
            check_export(repo, subdir, tree, args.version, expected, algorithm)
            if not args.origin and not (args.clone / ".git").exists():
                raise ReleaseError("the first release needs --origin")
            identity = (git(repo, "config", "user.name"),
                        git(repo, "config", "user.email"))
            prepare(args.clone, args.origin, identity)
            if git(args.clone, "status", "--porcelain", "--untracked-files=all"):
                raise ReleaseError("The shipping checkout has uncommitted files.")
            if git(args.clone, "tag", "--list", tag(args.version)):
                raise ReleaseError(f"The shipping tag {tag(args.version)} exists.")
            source = releases.source_from_origin(
                git(args.clone, "remote", "get-url", "origin"))
            if source != build_release.SOURCE:
                raise ReleaseError("The shipping origin differs from the source embedded by the build.")
            release_files(args.clone, args.version, tree, expected, algorithm, args.publisher)
            current, _ = development_source(repo, subdir)
            parity.require_match(expected, current, "Candidate source")
            publish(tree, args.clone, args.version, args.title)
            files = verify_release(repo, subdir, args.clone, args.version, args.publisher)
        print(git(args.clone, "show", "--stat", "--format=%s%n", "HEAD"))
        print(f"{len(files)} files verified across all three targets.")
        print(f"\nReleased {subject(args.version)} in {args.clone}; push with "
              f"--push.")
        return 0
    except (ReleaseError, build_release.BuildError, tarfile.TarError, OSError,
            ValueError, EOFError) as error:
        print(f"release: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
