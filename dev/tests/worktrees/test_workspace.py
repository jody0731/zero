"""Real workbench protocol, checkout bounds and Git index operations."""

from concurrent.futures import ThreadPoolExecutor
import os

import pytest

from client.connection import Connection, ProtocolError
from components.worktrees import service
from components.worktrees.checkout import Checkout, EDIT_BYTES, PAGE_SIZE, PREVIEW_BYTES
from components.worktrees.diff import Changes, Comparison
from helpers import server_process
from protocol.messages import request
from protocol.version import PROTOCOL
from test_worktree_server import _git, _init_repo, _make_server


def test_editor_admission_current_revision_and_replay(paths, tmp_path):
    repo = tmp_path / "work"
    _init_repo(repo)
    item = repo / "sub" / "data.txt"
    item.chmod(0o750)
    with server_process(paths, tmp_path, []):
        client = Connection(paths)
        sid = client.start("Checkout", workspace=str(repo))["session"]
        directory = str(repo.resolve())
        selected = {"session": sid, "directory": directory}
        with pytest.raises(ProtocolError, match="human"):
            Connection(paths, source="mcp").call(request("workspace/tree", **selected))
        with pytest.raises(ProtocolError, match="changed"):
            client.call(request("workspace/tree", session=sid, directory=str(tmp_path)))
        reply = client.call(request("workspace/tree", **selected))
        assert [(row["name"], row["directory"]) for row in reply["entries"]] == [
            ("file.txt", False), ("sub", True)
        ]
        path = "sub/data.txt"
        opened = client.call(request("workspace/read", **selected, path=path))["file"]
        assert opened["text"] == "sub\n"
        edit = request("workspace/save", **selected, path=path,
                       revision=opened["revision"], text="a familiar Ω\r\n", id="first")
        result = client.call(edit)
        assert result["revision"] != opened["revision"]
        assert item.read_bytes() == "a familiar Ω\r\n".encode()
        assert item.stat().st_mode & 0o777 == 0o750
        item.write_text("another writer")
        assert client.call(edit)["replayed"]
        with pytest.raises(ProtocolError, match="changed"):
            client.call({**edit, "id": "other"})
        assert item.read_text() == "another writer"
        diff = client.call(request("workspace/diff", **selected))["diff"]
        assert diff["path"] == path
        change = request("workspace/stage", **selected, view="unstaged", path=path,
                         revision=diff["revision"], hunk=0, id="stage")
        assert client.call(change)["staged"]
        assert _git(repo, "show", ":" + path).stdout == "another writer"
        assert _git(repo, "ls-files", "-s", "--", path).stdout.startswith("100644")
        assert client.call(change)["replayed"]
        staged = client.call(request("workspace/diff", **selected, view="staged"))["diff"]
        assert staged["can_stage"] and staged["files"] == [path]
        assert not client.call({**change, "view": "staged", "revision": staged["revision"],
                                "id": "unstage"})["staged"]
        assert _git(repo, "show", ":" + path).stdout == "sub\n"


def test_editor_bounded_pages_files_no_follow_and_concurrent_save(paths, tmp_path):
    root = tmp_path / "files"
    root.mkdir()
    view = Checkout(root, paths)
    for i in range(PAGE_SIZE + 1):
        (root / f"file-{i:03d}").touch()
    (root / "private").symlink_to(paths.home, target_is_directory=True)
    (root / "symlink").symlink_to(root / "file-001")
    os.mkfifo(root / "fifo")
    first = view.tree()
    last = view.tree(after=first["next_after"])
    assert len(first["entries"]) == PAGE_SIZE
    assert [row["name"] for row in last["entries"]] == [f"file-{PAGE_SIZE:03d}"]
    assert last["next_after"] is None
    for invalid in ("..", "..//", "/root", "folder/../file-000", "file:ads", r"C:\a",
                    ".Git/HEAD", "private/user", "symlink", "fifo"):
        with pytest.raises(ValueError):
            view.read(invalid)
    large = root / "large"
    large.write_bytes(b"z" * (EDIT_BYTES + 1))
    with pytest.raises(ValueError, match="editor limit"):
        view.read("large")
    large.write_bytes(b"\x89PNG\r\n\x1a\n" + bytes(PREVIEW_BYTES))
    with pytest.raises(ValueError, match="preview limit"):
        view.read("large")
    large.write_bytes(b"\x89PNG\r\n\x1a\n")
    assert view.read("large")["data"] == "iVBORw0KGgo="
    large.write_bytes(b"\x00\xff")
    assert view.read("large")["media_type"] == "application/octet-stream"
    revision = view.read("file-000")["revision"]

    def save(text):
        try:
            view.save("file-000", revision, text)
        except ValueError as error:
            assert "changed on disk" in str(error)
            return None
        return text

    with ThreadPoolExecutor(max_workers=8) as pool:
        winners = list(filter(None, pool.map(save, map(str, range(8)))))
    assert winners == [(root / "file-000").read_text()]
    with pytest.raises(ValueError, match="private"):
        Checkout(paths.home.parent, paths).tree(paths.home.name)


def test_literal_subfolder_untracked_and_partial_hunks(paths, tmp_path):
    repo = tmp_path / "checkout"
    _init_repo(repo)
    folder = repo / "sub"
    name = "a[01] b.txt"
    path = folder / name
    initial = "".join(f"line {i}\n" for i in range(24))
    path.write_text(initial)
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "many lines")
    (repo / "outside").write_text("elsewhere")
    changed = initial.replace("line 0\n", "first\n").replace("line 23\n", "last")
    path.write_text(changed)
    working = Changes(Checkout(folder, paths), Comparison("unstaged"))
    snapshot = working.preview()
    assert snapshot["files"] == [name] and len(snapshot["hunks"]) == 2
    assert "No newline" in snapshot["hunks"][1]
    path.write_text(changed + "\n")
    with pytest.raises(ValueError, match="changed"):
        working.stage(name, snapshot["revision"], 1)
    path.write_text(changed)
    with pytest.raises(ValueError, match="hunk"):
        working.stage(name, snapshot["revision"], True)
    working.stage(name, snapshot["revision"], 1)
    assert _git(repo, "show", ":sub/" + name).stdout == initial.replace("line 23\n", "last")
    assert len(working.preview()["hunks"]) == 1
    new = "new.txt"
    (folder / new).write_bytes(b"abc\r\n")
    preview = working.preview(new)
    assert preview["hunks"][0].endswith("+abc\r\n")
    working.stage(new, preview["revision"], 0)
    assert _git(repo, "show", ":sub/new.txt").stdout == "abc\n"
    with pytest.raises(ValueError, match="changed"):
        working.preview("data.txt")
    with pytest.raises(ValueError, match="outside"):
        Changes(Checkout(tmp_path, paths), Comparison("unstaged"))


def test_turn_commit_snapshot_and_live_working_changes(tmp_path, monkeypatch):
    server, runtime, _ = _make_server(tmp_path, monkeypatch)
    repo = tmp_path / "repo"
    start = _init_repo(repo)
    collect = service.collect_git_state

    def commit_before_finalizing(directory, **kwargs):
        (repo / "file.txt").write_text("committed\n")
        _git(repo, "commit", "-am", "during turn")
        return collect(directory, **kwargs)

    def call(name, **fields):
        body = request(name, **fields) if name == "session/read" else request(name, source="web", **fields)
        result = server.reply_to(name, body, PROTOCOL)
        assert result["ok"], result
        return result

    try:
        monkeypatch.setattr(service, "collect_git_state", commit_before_finalizing)
        sid = call("session/submit", id="new", text="change", workspace=str(repo))["session"]
        assert runtime.wait(timeout=10)
        monkeypatch.setattr(service, "collect_git_state", collect)
        end = _git(repo, "rev-parse", "HEAD").stdout.strip()
        assert end != start
        records = call("session/read", session=sid)["records"]
        record, = [r for r in records if r["entry"]["type"] == "sessions/turn_end"]
        assert record["entry"]["fields"]["git_state"]["start_head_sha"] == start
        selection = dict(session=sid, directory=str(repo), turn_seq=record["seq"])
        (repo / "sub" / "data.txt").write_text("after")
        turn = call("workspace/diff", view="turn", **selection)["diff"]
        assert turn["revisions"] == [start, end]
        assert turn["files"] == ["file.txt"] and not turn["can_stage"]
        assert "+committed" in turn["hunks"][0]
        since = call("workspace/diff", view="since_turn", **selection)["diff"]
        assert since["revisions"] == [end] and since["files"] == ["sub/data.txt"]
    finally:
        runtime.stop(timeout=5)
