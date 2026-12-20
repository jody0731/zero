"""ZERO's files across versions (design rule 10): every write in ZERO's home is
whole or not at all, through one writer (paths.write_whole); a change read,
made and written back is one writer's at a time (paths.changing); each file
ZERO reads back states its format, and a reader takes what it knows of a
file and reports the rest."""

import ast
import json
import os
import sqlite3
import stat
import threading
import time
from pathlib import Path

import pytest

import paths as where
import settings
from components.model.apis import APIS
from dev.release_parity import source_paths

HERE = Path(__file__).resolve().parents[2]


# ------------------------------------------------------------- the writer


def test_exclusive_publication_preserves_a_concurrent_winner(tmp_path, monkeypatch):
    target = tmp_path / "saved.py"
    publish = where.files.link

    def competing_writer(*args, **kwargs):
        target.write_bytes(b"first")
        return publish(*args, **kwargs)

    monkeypatch.setattr(where.files, "link", competing_writer)
    with pytest.raises(FileExistsError):
        where.write_whole_inside(tmp_path, target.name, b"second", mode=0o600, exclusive=True)
    assert target.read_bytes() == b"first"
    assert list(tmp_path.iterdir()) == [target]


def test_a_write_cut_off_leaves_the_old_file_and_no_draft(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text("old = 1\n")

    def pieces():
        yield b"new = 1\n"
        raise OSError("the disk filled")

    with pytest.raises(OSError):
        where.write_whole(path, pieces())
    assert path.read_text() == "old = 1\n"
    assert [p.name for p in tmp_path.iterdir()] == ["config.toml"]


def test_a_write_keeps_the_files_mode_and_a_new_one_takes_the_given(tmp_path):
    kept = tmp_path / "ZERO.md"
    kept.write_text("old\n")
    kept.chmod(0o640)
    where.write_whole(kept, "new\n")
    assert kept.read_text() == "new\n"
    assert stat.S_IMODE(kept.stat().st_mode) == 0o640
    fresh = tmp_path / "keys.toml"
    where.write_whole(fresh, "k = 1\n", mode=0o600)
    assert stat.S_IMODE(fresh.stat().st_mode) == 0o600


def test_a_new_file_without_a_mode_follows_the_umask_unflipped(tmp_path):
    # The memory tool once set the process's umask to 0 and back to learn
    # it, in a server whose other threads make files meanwhile
    seen = []
    real = os.umask

    def umask(mask):
        seen.append(mask)
        return real(mask)

    os.umask = umask
    try:
        where.write_whole(tmp_path / "a.md", "a\n")
    finally:
        os.umask = real
    assert seen == []
    mode = stat.S_IMODE((tmp_path / "a.md").stat().st_mode)
    assert mode == 0o666 & ~where.UMASK


def test_two_changes_at_once_both_land(tmp_path):
    path = tmp_path / "permissions.toml"
    path.write_text("")

    def add(line):
        with where.changing(path):
            text = path.read_text()
            time.sleep(0.05)
            where.write_whole(path, text + line)

    threads = [threading.Thread(target=add, args=(f"{n}\n",)) for n in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(path.read_text().split()) == ["0", "1", "2", "3"]


# The writes that aren't a file's whole content, each as its own rule says,
# by how many there are in each file: a session's log (rule 9: appended by
# one writer and a torn tail repaired), a job's output and the logs of crashes and of a detached
# server (streams), locks (held, never read for data); and what ZERO writes
# outside its home: the workspace's files (the sandboxed writer, in the
# sandbox), the stand-ins' runner (an empty file it holds), schema.json (the
# tests write it)
NOT_THE_HOMES = {
    "sessions/log.py": (5, "log creation, appends, writable sync handle, tail repair, and atomic fork copies"),
    "sessions/lock.py": (1, "a session's lock"),
    "operating_system/display_lock.py": (1, "the per-user physical display's locks"),
    "operating_system/logs.py": (1, "rotating detached service and TUI crash logs"),
    "components/jobs/process.py": (2, "a job's output, streamed"),
    "components/attachments/store.py": (
        7, "content-addressed single-publish 0400 blobs and staging temp files",
    ),
    "components/files/sandboxed_io.py": (2, "the workspace, inside the sandbox"),
    "components/files/reader_worker.py": (
        1, "staged temp file inside isolated reader worker",
    ),
    "operating_system/windows/sandbox.py": (1, "a private PowerShell command file"),
    "operating_system/windows/job.py": (1, "the write side of a command pipe"),
    "operating_system/inputs.py": (1, "isolated reader input copy"),
    "operating_system/linux/files.py": (2, "private display-server configuration and startup scripts"),
    "operating_system/linux/worktree_config.py": (1, "external managed Git admin reservation"),
    "protocol/schema.py": (1, "schema.json, written by the tests"),
    "components/mcp_servers/connections.py": (1, "an MCP server's stderr, a pipe"),
    "operating_system/macos/services.py": (2, "whole ephemeral launchd job description"),
    "operating_system/shared_home_lock.py": (1, "a native home lock outside the home"),
    "operating_system/posix_files.py": (1, "descriptor-relative atomic publication"),
    "operating_system/build.py": (1, "standalone native dispatcher staging"),
    "build_release.py": (2, "copies official engine and workbench assets to a candidate folder"),
    "installation/install_folder.py": (4, "installation and update locks, leases and whole generation rename"),
    "installation/web_host.py": (1, "the installed HTTP listener lease outside the home"),
    "installation/releases.py": (2, "streamed archive, renamed once verified"),
    "apps/cli/commands.py": (
        1, "user --output audio file",
    ),
    "operating_system/audio.py": (1, "temp audio file for OS playback"),
    "components/media/dictation.py": (
        1, "temp WAV file for batch STT fallback outside ZERO's home",
    ),
    "components/attachments/hooks.py": (
        1, "disposable temp file for hosted media attachment ingest",
    ),
    "components/files/tool.py": (
        2, "disposable host-owned temp copy of isolated worker output",
    ),
    "components/media/tools.py": (
        2, "temp staging file for generated media and standalone output",
    ),
}


def writable_mode(node):
    if not isinstance(node, ast.Constant) or not isinstance(node.value, str):
        return False
    flags = set(node.value)
    return flags.issubset("rwaxbt+") and not flags.isdisjoint("wax+")


def writes(tree):
    """The lines of a module that write a file."""
    found = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        name = node.func.attr if isinstance(node.func, ast.Attribute) else (
            node.func.id if isinstance(node.func, ast.Name) else "")
        if name in ("write_text", "write_bytes", "replace", "mkstemp",
                    "NamedTemporaryFile", "copyfile", "copy2"):
            if name == "replace" and not (
                    isinstance(node.func, ast.Attribute)
                    and ast.unparse(node.func.value) in ("os", "files", "operating_system.files")):
                continue
            found.append(node.lineno)
        if name == "open" and isinstance(node.func, ast.Attribute) and \
                any(flag in ast.unparse(node) for flag in
                    ("O_CREAT", "O_WRONLY", "O_RDWR")):
            found.append(node.lineno)
        if name in ("open", "fdopen"):
            # Path.open takes the mode first, while open and fdopen take the path or fd.
            if any(writable_mode(arg) for arg in node.args[1:2]) or (
                isinstance(node.func, ast.Attribute) and name == "open"
                and len(node.args) == 1 and writable_mode(node.args[0])
            ):
                found.append(node.lineno)
        for keyword in node.keywords:
            if keyword.arg == "mode" and writable_mode(keyword.value):
                found.append(node.lineno)
    return found


def test_write_inventory_distinguishes_file_modes_from_session_modes():
    tree = ast.parse(
        "box.mount_plan(mode='readOnly', network='off')\n"
        "target.open(mode='wb')\n"
        "open(path, mode='a+')\n"
        "os.fdopen(fd, mode='xt')\n"
        "open(path, 'r+b')\n"
        "target.open(mode='r+')\n"
        "open(path, mode='rb')\n"
        "files.replace(temp, output)\n"
        "target.open('xb')\n"
        "target.open('rb')\n"
    )
    assert writes(tree) == [2, 3, 4, 5, 6, 8, 9]


def test_every_write_in_zeros_home_goes_through_one_writer():
    found = {}
    for path in sorted(source_paths(HERE)):
        if path.suffix != ".py":
            continue
        relative = path.as_posix()
        if relative in ("paths.py", "custody/store.py", "custody/oauth.py"):
            # Credentials require a separate descriptor-relative writer and lock.
            continue
        lines = writes(ast.parse((HERE / path).read_text()))
        allowed = NOT_THE_HOMES.get(relative, (0, ""))[0]
        if len(lines) != allowed:
            found[relative] = sorted(lines)
    assert found == {}


# ------------------------------------------- a format on each file ZERO reads


def test_config_toml_states_its_format(paths):
    settings.save({"max_jobs": 7})
    text = where.config_file().read_text()
    assert f"file_format = {settings.FILE_FORMAT}" in text
    assert settings.load()["max_jobs"] == 7


def test_a_newer_config_is_read_for_what_this_zero_knows(paths):
    where.config_file().write_text(
        "file_format = 9\nmax_jobs = 7\nturbo = true\n\n[tui]\ntheme = \"nord\"\n")
    notes = []
    values = settings.load(notes=notes)
    assert values["max_jobs"] == 7 and "turbo" not in values
    assert any("newer" in note for note in notes)
    assert any("turbo" in note for note in notes)


def test_a_setting_this_zero_doesnt_know_survives_a_save(paths):
    where.config_file().write_text("turbo = true\nmax_jobs = 7\n")
    settings.save({**settings.load(), "max_jobs": 8})
    text = where.config_file().read_text()
    assert "turbo = true" in text and "max_jobs = 8" in text
    assert "[tui]" not in text


def test_the_old_top_level_theme_doesnt_stop_the_server(paths):
    where.config_file().write_text('theme = "nord"\nmouse = false\nmax_jobs = 7\n')
    notes = []
    assert settings.load(notes=notes)["max_jobs"] == 7
    assert any("theme" in note and "mouse" in note for note in notes)


def test_models_toml_with_retired_or_unknown_lines_still_loads(paths):
    from components.model import servers
    where.models_file().write_text(
        "file_format = 1\n[mine]\nurl = \"http://m/v1\"\ncontext_window = 1000\n"
        "thinking = true\njson_format = false\nshiny = 1\n")
    servers.CACHE.clear()
    assert servers.table()["mine"]["url"] == "http://m/v1"
    notes = servers.notes()
    assert any("thinking" in note for note in notes)
    assert any("shiny" in note for note in notes)


def test_a_newer_models_toml_is_read_and_said(paths):
    from components.model import servers
    where.models_file().write_text(
        "file_format = 5\n[mine]\nurl = \"http://m/v1\"\n")
    servers.CACHE.clear()
    assert "mine" in servers.table()
    assert any("newer" in note for note in servers.notes())


def test_the_model_features_record_states_its_format(paths):
    from components.model import features
    features.save_record("m", {"api": "chat_completions", "features": {},
                               "measured_at": 1})
    data = json.loads(features.features_file().read_text())
    assert data["file_format"] == features.FILE_FORMAT
    assert "m" in data["models"]
    assert features.record("m", APIS["chat_completions"])["features"] == {}


def test_only_current_unexpired_model_features_survive_reboot(paths):
    from components.model import features
    features.features_file().parent.mkdir(parents=True, exist_ok=True)
    features.features_file().write_text(json.dumps(
        {"m": {"api": "chat_completions", "features": {"strict_json": True},
               "measured_at": 1}, "broken": 5}))
    api = APIS["chat_completions"]
    assert features.record("m", api) is None
    assert features.record("broken", api) is None
    features.save_record("m", {"api": api.NAME, "features": {"strict_json": True}})
    features.invalidate_cache()
    assert features.record("m", api)["features"] == {"strict_json": True}
    assert features.record("broken", api) is None


def test_the_database_states_its_format(tmp_path):
    from server.store import FILE_FORMAT, Store
    Store(tmp_path / "state.sqlite")
    db = sqlite3.connect(tmp_path / "state.sqlite")
    assert db.execute("PRAGMA user_version").fetchone()[0] == FILE_FORMAT


def test_a_log_from_a_newer_zero_isnt_read_as_an_old_one(tmp_path):
    from core import timeline
    from sessions.log import Log
    newer = timeline.LOG_FORMAT + 1
    path = tmp_path / "a.jsonl"
    data = json.dumps({"seq": 1, "type": "session", "format": newer}) + "\n"
    path.write_text(data)
    log = Log(path)
    with pytest.raises(timeline.NewerLog) as caught:
        log.records()
    assert caught.value.found == newer
    with pytest.raises(timeline.NewerLog, match="newer ZERO"):
        log.append("user", text="new input")
    assert path.read_text() == data
    assert [p.name for p in tmp_path.iterdir()] == ["a.jsonl"]


def test_the_full_screens_table_keeps_what_it_doesnt_know(paths):
    from apps.tui import config
    where.config_file().write_text(
        '[tui]\ntheme = "nord"\nsparkles = true\n\n[tui.keys]\nwarp = "f9"\n')
    notes = []
    values = config.load(notes=notes)
    assert values["theme"] == "nord"
    assert any("sparkles" in note for note in notes)
    config.save({**values, "theme": "dracula"})
    text = where.config_file().read_text()
    assert 'theme = "dracula"' in text and "sparkles = true" in text
    assert 'warp = "f9"' in text


def test_a_key_bound_for_an_action_this_zero_lacks_is_kept():
    from apps.tui.settings_view import changed_keys
    from apps.tui import keybindings
    some = next(iter(keybindings.ACTIONS))
    kept = changed_keys({"warp": "f9", some: keybindings.ACTIONS[some].keys})
    assert kept == {"warp": "f9"}


def test_a_linked_file_is_written_through_its_link(tmp_path):
    # A dotfiles repo's config link stays, and its own file changes.
    real = tmp_path / "dotfiles" / "config.toml"
    real.parent.mkdir()
    real.write_text("old\n")
    link = tmp_path / "home" / "config.toml"
    link.parent.mkdir()
    link.symlink_to(real)
    with where.changing(link):
        where.write_whole(link, "new\n")
    assert link.is_symlink() and real.read_text() == "new\n"
    assert [p.name for p in link.parent.iterdir()] == ["config.toml"]


def test_the_mcp_schema_cache_states_its_format_and_mode(paths):
    from components.mcp_servers import cache, listed
    from mcp.types import Tool

    entry = listed.Entry(name="tests", command="echo", env={"SECRET": "top-secret"})
    target = where.mcp_schema_cache_file()
    wrote = cache.save_server(
        target, "tests", entry,
        [Tool(name="ping", description="Ping", inputSchema={"type": "object"})],
        "2025-03-26", {"name": "tests", "version": "1.0"},
    )
    assert wrote is True
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    raw = target.read_text()
    assert "top-secret" not in raw
    data = json.loads(raw)
    assert data["file_format"] == cache.FILE_FORMAT
    assert "tests" in data["servers"]
    loaded = cache.read_cache(target)
    assert "tests" in loaded and loaded["tests"].tools[0].name == "ping"
