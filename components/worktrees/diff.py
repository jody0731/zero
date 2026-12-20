"""Present one checkout's Git changes. Only Git's current text hunks enter the index."""

from dataclasses import dataclass
import hashlib
from pathlib import Path
import re
import subprocess
import tempfile

from components.worktrees import git_state


MAX_PATCH_BYTES = 1024 * 1024
MAX_FILES = 300
MAX_HUNKS = 500
DIFF = (
    "diff", "--no-color", "--no-ext-diff", "--no-textconv", "--no-renames",
    "--src-prefix=a/", "--dst-prefix=b/", "--unified=3", "--inter-hunk-context=0",
)


def text(data):
    return data.decode("utf-8", errors="replace")


def fingerprint(data):
    return hashlib.sha256(data).hexdigest()


def split_patch(patch):
    """Preserve exact bytes, including CRLF and Git's missing-newline marker."""
    starts = [match.start() for match in re.finditer(rb"^@@ -[0-9]", patch, re.MULTILINE)]
    if len(starts) > MAX_HUNKS:
        raise ValueError("More than 500 hunks. Inspect this file in the terminal.")
    if not starts:
        return patch, []
    return patch[:starts[0]], [patch[start:end] for start, end in zip(starts, [*starts[1:], len(patch)])]


@dataclass(frozen=True, slots=True)
class Comparison:
    view: str
    revisions: tuple = ()

    @property
    def arguments(self):
        if self.view == "staged":
            return ("--cached",)
        if self.view == "unstaged":
            return ()
        if self.view not in ("turn", "since_turn", "branch") or not self.revisions or not all(
            isinstance(sha, str) and re.fullmatch(r"[a-f0-9]{40}(?:[a-f0-9]{24})?", sha)
            for sha in self.revisions
        ):
            raise ValueError("This comparison needs a recorded Git revision.")
        return self.revisions

    @property
    def includes_new(self):
        return self.view not in ("turn", "staged")


class Changes:
    def __init__(self, checkout, comparison):
        self.checkout = checkout
        self.comparison = comparison
        context = git_state.repository(checkout.root)
        if context is None:
            raise ValueError("This workspace is outside a Git repository.")
        self.repo, self.flags = context
        self.prefix = checkout.root.relative_to(self.repo)

    def git(self, *args, patch=None, difference=False):
        # A pipe-sized preview must never require keeping the entire diff in memory.
        with tempfile.TemporaryFile() as output:
            try:
                result = subprocess.run(
                    ["git", *git_state.SAFE_GIT_CONFIG_FLAGS, *self.flags, "--literal-pathspecs",
                     "-C", str(self.repo), *args],
                    stdin=subprocess.DEVNULL if patch is None else None, input=patch,
                    stdout=output, stderr=subprocess.PIPE, timeout=git_state.GIT_TIMEOUT_SECONDS,
                    env=git_state.safe_git_env(optional_locks=patch is None),
                )
            except subprocess.TimeoutExpired:
                raise ValueError("Git reached its time limit. Refresh the comparison.") from None
            if result.returncode and not (difference and result.returncode == 1):
                raise ValueError(text(result.stderr[:800]).strip() or "Git could not read this comparison.")
            if output.tell() > MAX_PATCH_BYTES:
                raise ValueError("The comparison exceeds 1 MiB. Select a smaller file or use the terminal.")
            output.seek(0)
            return output.read()

    def names(self):
        folder = self.prefix.as_posix()
        data = self.git(*DIFF, "--name-only", "-z", *self.comparison.arguments, "--", folder)
        if self.comparison.includes_new:
            data += self.git("ls-files", "-z", "--others", "--exclude-standard", "--", folder)
        found = set()
        for raw in data.split(b"\0"):
            if not raw:
                continue
            try:
                name = Path(raw.decode("utf-8")).relative_to(self.prefix).as_posix()
                found.add(self.checkout.check(name))
            except ValueError:
                continue
        return sorted(found)

    def patch(self, name, names):
        name = self.checkout.check(name)
        if name not in names:
            raise ValueError("This diff changed. Refresh before selecting a file.")
        path = (self.prefix / name).as_posix()
        result = self.git(*DIFF, *self.comparison.arguments, "--", path)
        if not result and self.comparison.includes_new:
            new = self.git("ls-files", "--others", "--exclude-standard", "-z", "--", path)
            if new == path.encode() + b"\0":
                # Check that this is a bounded regular file, including all parent components.
                self.checkout.read(name)
                result = self.git(*DIFF, "--no-index", "--", "/dev/null", path, difference=True)
        if result.count(b"\ndiff --git ") or result.startswith(b"diff --cc "):
            raise ValueError("Choose one regular file without merge conflicts.")
        return result

    def preview(self, path=None, *, after=""):
        if not isinstance(after, str):
            raise ValueError("The page cursor must name a file.")
        current = self.names()
        names = [name for name in current if name > after]
        if path is None:
            path = names[0] if names else ""
        patch = self.patch(path, current) if path else b""
        header, hunks = split_patch(patch)
        editable = self.comparison.view in ("unstaged", "staged")
        return {
            "files": names[:MAX_FILES], "next_after": names[MAX_FILES - 1] if len(names) > MAX_FILES else None,
            "path": path, "revision": fingerprint(patch), "header": text(header),
            "hunks": [text(chunk) for chunk in hunks], "can_stage": editable and bool(hunks),
            "revisions": list(self.comparison.revisions),
        }

    def stage(self, name, revision, index):
        if self.comparison.view not in ("staged", "unstaged"):
            raise ValueError("Choose working or staged changes.")
        patch = self.patch(name, self.names())
        if fingerprint(patch) != revision:
            raise ValueError("This diff changed. Refresh before selecting a hunk.")
        header, hunks = split_patch(patch)
        if type(index) is not int or not 0 <= index < len(hunks):
            raise ValueError("Select a current text hunk.")
        # Selecting just text leaves independent executable-bit changes where they are.
        header = re.sub(rb"^(?:old|new) mode [0-7]+\n", b"", header, flags=re.MULTILINE)
        reverse = ("--reverse",) if self.comparison.view == "staged" else ()
        self.git("apply", "--cached", "--whitespace=nowarn", *reverse, "-", patch=header + hunks[index])
        return {"staged": not reverse}
