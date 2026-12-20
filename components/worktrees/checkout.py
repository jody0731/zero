"""Human file operations on one server-selected workspace, including linked checkouts."""

import base64
from contextlib import contextmanager
import hashlib
import heapq
from pathlib import Path, PurePosixPath
import stat
import threading

from operating_system import files
import paths


PAGE_SIZE = 200
EDIT_BYTES = 384 * 1024
PREVIEW_BYTES = 2 * 1024 * 1024
_WRITERS = tuple(threading.Lock() for _ in range(64))


def image_type(data):
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def relative(name, *, allow_empty=False):
    if not name and allow_empty and name == "":
        return ""
    if (not isinstance(name, str) or not name or len(name) > 4096
            or any(c in name for c in "\0\\:") or any(
                part.rstrip(" .").casefold() in ("", ".git") for part in name.split("/")
            )):
        raise ValueError("Choose a file or folder inside the checkout.")
    name.encode("utf-8")
    return name


def order(name):
    return name.casefold(), name


class Checkout:
    def __init__(self, workspace, home, managed=None, *, agent_workspace=None, mode="workspace"):
        current = Path(workspace)
        if not current.is_absolute() or current == current.parent:
            raise ValueError("Choose a workspace below the filesystem root.")
        self.root = current.resolve(strict=True)
        if current != self.root or not self.root.is_dir():
            raise ValueError("The workspace moved. Reopen the session after choosing its location.")
        self.covers = set()
        managed_root = Path(managed["path"]) if managed else None
        # Only a server-pinned workspace or a verified linked checkout may
        # live under the application home.
        dedicated = Path(agent_workspace) if agent_workspace else None
        home_root = home.home.resolve()
        admitted = (dedicated is not None and dedicated.parent == home_root / "workspaces"
                    and self.root.is_relative_to(dedicated))
        if managed_root and self.root.is_relative_to(managed_root):
            info = managed_root.stat()
            if tuple(managed["path_identity"]) != (info.st_dev, info.st_ino):
                raise ValueError("The managed worktree changed on disk.")
            admitted = managed_root.parent == home.worktrees.resolve()
        for path in home.control if mode != "full" else ():
            for target in (path, path.resolve()):
                if self.root.is_relative_to(target):
                    if target == home_root and admitted:
                        continue
                    raise ValueError("This workspace belongs to a private application directory.")
                if target.is_relative_to(self.root):
                    self.covers.add(target)
        if ".git" in {part.casefold() for part in self.root.parts}:
            raise ValueError("Choose a checkout outside Git metadata.")

    def check(self, path, *, folder=False):
        name = relative(path, allow_empty=folder)
        target = self.root / PurePosixPath(name)
        if any(target.is_relative_to(cover) for cover in self.covers):
            raise ValueError("This path belongs to a private application directory.")
        return name

    @contextmanager
    def directory(self, name=""):
        root = self.root
        target = root / PurePosixPath(self.check(name, folder=True))
        with paths.open_directory_inside(root.anchor, target.relative_to(root.anchor)) as handle:
            yield handle

    def tree(self, name="", after=""):
        if not isinstance(after, str):
            raise ValueError("The folder cursor must name an entry.")

        def visible(handle):
            for child in files.listdir(handle):
                if order(child) <= order(after):
                    continue
                try:
                    self.check((PurePosixPath(name) / child).as_posix())
                    info = files.lstat(child, dir_fd=handle)
                    if stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode):
                        yield {"name": child, "directory": stat.S_ISDIR(info.st_mode),
                               "size_bytes": info.st_size}
                except (OSError, ValueError):
                    continue

        with self.directory(name) as handle:
            page = heapq.nsmallest(PAGE_SIZE + 1, visible(handle), key=lambda item: order(item["name"]))
        more = len(page) > PAGE_SIZE
        return {"path": name, "entries": page[:PAGE_SIZE],
                "next_after": page[PAGE_SIZE - 1]["name"] if more else None}

    def read(self, name):
        name = self.check(name)
        with self.directory() as handle:
            data, clipped = paths.read_bounded_inside(handle, name, PREVIEW_BYTES)
        if clipped:
            raise ValueError("This file exceeds the 2 MiB preview limit.")
        item = {"path": name, "size_bytes": len(data), "revision": hashlib.sha256(data).hexdigest()}
        media = image_type(data)
        if media:
            return {**item, "media_type": media, "data": base64.b64encode(data).decode("ascii")}
        if b"\0" in data:
            return {**item, "media_type": "application/octet-stream"}
        try:
            text = data.decode("utf-8")
        except UnicodeError:
            return {**item, "media_type": "application/octet-stream"}
        if len(data) > EDIT_BYTES:
            raise ValueError("This text file exceeds the 384 KiB editor limit.")
        return {**item, "media_type": "text/plain", "text": text}

    def save(self, name, revision, text):
        name = self.check(name)
        if not isinstance(text, str) or "\0" in text:
            raise ValueError("The editor saves UTF-8 text.")
        data = text.encode("utf-8")
        if len(data) > EDIT_BYTES:
            raise ValueError("This text file exceeds the 384 KiB editor limit.")
        parent, _, leaf = name.rpartition("/")
        with _WRITERS[hash((self.root, name)) % len(_WRITERS)], self.directory(parent) as handle:
            before, clipped = paths.read_bounded_inside(handle, leaf, EDIT_BYTES)
            if clipped or hashlib.sha256(before).hexdigest() != revision:
                raise ValueError("This file changed on disk. Reopen it to compare before saving.")
            if b"\0" in before:
                raise ValueError("The editor saves UTF-8 text.")
            before.decode("utf-8")
            if before != data:
                paths.write_whole_inside(handle, leaf, data)
        return {"revision": hashlib.sha256(data).hexdigest(), "size_bytes": len(data)}
