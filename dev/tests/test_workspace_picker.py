"""The person's folder browser lists folders, not file contents."""

import pytest

from components.files.folders import PAGE_FOLDERS
from components.files.service import FilesService
from server.services import Refused


def test_folder_pages_are_sorted_and_exclude_files(tmp_path):
    names = [f"folder-{i:03}" for i in range(PAGE_FOLDERS + 3)]
    for name in reversed(names):
        (tmp_path / name).mkdir()
    (tmp_path / "private.txt").write_text("not returned")
    service = FilesService()
    first = service.list_message({"path": str(tmp_path)})
    second = service.list_message({"path": first["path"],
                                   "after": first["next_after"]})
    assert [row["name"] for row in first["folders"] + second["folders"]] == names
    assert second["next_after"] is None
    assert first["parent"] == str(tmp_path.parent)
    assert all(row["path"] == str(tmp_path / row["name"])
               for row in first["folders"])


@pytest.mark.parametrize("payload", [{"path": "relative"}, {"path": 2},
                                    {"after": 2}, {"path": "/missing\x00"}])
def test_invalid_folder_request_is_refused(payload):
    with pytest.raises(Refused):
        FilesService().list_message(payload)


def test_files_and_missing_paths_are_refused(tmp_path):
    path = tmp_path / "file"
    path.write_text("not a folder")
    for item in (path, tmp_path / "missing"):
        with pytest.raises(Refused):
            FilesService().list_message({"path": str(item)})


def test_home_and_symlink_navigation(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    child = tmp_path / "child"
    child.mkdir()
    link = tmp_path / "link"
    link.symlink_to(child, target_is_directory=True)
    service = FilesService()
    assert service.list_message({})["path"] == str(tmp_path)
    assert service.list_message({"path": str(link)})["path"] == str(child)
