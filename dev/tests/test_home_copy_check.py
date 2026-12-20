"""The upgrade gate reads the installed layout, including bundled releases."""

import io
import json
import sqlite3
import subprocess
import tarfile
from contextlib import closing, contextmanager
from pathlib import Path

import pytest

from dev import home_copy_check
from dev.home_copy_check import (
    check,
    default_installed,
    git_worktree,
    installed_paths,
    main,
    model_reading,
    repo_root,
    resolve_source_tree,
)


def git(folder, *args):
    return subprocess.run(
        ["git", "-C", str(folder), *args],
        check=True, capture_output=True, text=True,
    ).stdout.strip()


def make_repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.name", "Tester")
    git(repo, "config", "user.email", "tester@example.invalid")
    (repo / "sub").mkdir()
    (repo / "sub" / "marker.txt").write_text("v1\n")
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "first")
    (repo / "sub" / "marker.txt").write_text("v2\n")
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "second")
    return repo


def test_bundled_interpreter_and_source(tmp_path):
    python = tmp_path / "python/bin/python3"
    python.parent.mkdir(parents=True)
    python.touch()
    assert installed_paths(tmp_path) == (python, tmp_path / "zero")


def test_legacy_clone_interpreter_and_source(tmp_path):
    assert installed_paths(tmp_path) == (tmp_path / ".venv/bin/python", tmp_path)


def test_default_prefers_current_release(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    from dev.engine_fixture import runnable
    from installation.install_folder import InstallFolder

    store = InstallFolder()
    current = runnable(store.release("0.8.0"), release="0.8.0")
    assert default_installed() != current
    store.switch("0.8.0")
    assert default_installed() == current
    assert installed_paths(current) == (current / "python/bin/python3", current / "zero")


def test_repo_root_resolves_main_and_linked_worktree(tmp_path):
    repo = make_repo(tmp_path)
    linked = tmp_path / "linked"
    git(repo, "worktree", "add", "--detach", str(linked), "HEAD")
    try:
        assert repo_root(repo / "sub") == repo.resolve()
        assert repo_root(linked / "sub") == linked.resolve()
    finally:
        git(repo, "worktree", "remove", "--force", str(linked))


def test_git_worktree_checks_out_ref_and_cleans_up(tmp_path):
    repo = make_repo(tmp_path)
    seen = None
    with git_worktree("HEAD~1", repo=repo) as worktree:
        seen = worktree
        assert (worktree / "sub" / "marker.txt").read_text() == "v1\n"
    assert not seen.exists()
    assert len(git(repo, "worktree", "list", "--porcelain").split("worktree ")) == 2

    failed_tree = None
    with pytest.raises(RuntimeError, match="boom"):
        with git_worktree("HEAD~1", repo=repo) as worktree:
            failed_tree = worktree
            raise RuntimeError("boom")
    assert not failed_tree.exists()
    assert len(git(repo, "worktree", "list", "--porcelain").split("worktree ")) == 2


def test_against_and_installed_are_mutually_exclusive(tmp_path):
    with pytest.raises(SystemExit) as exited:
        main(["--home", str(tmp_path), "--installed", str(tmp_path),
              "--against", "HEAD"])
    assert exited.value.code == 2
    with pytest.raises(ValueError, match="not both"):
        check(tmp_path, installed=tmp_path, against="HEAD")


def test_previous_copy_updates_before_the_candidate_reads_it(paths, tmp_path, monkeypatch, capsys, lab_dir):
    from client.connection import Connection
    from core import entries
    from helpers import in_process_server
    from paths import Paths
    from server.store import SCHEMA
    from sessions.log import Log

    source = paths.home
    paths.make()
    marker = source / "format.json"
    marker.write_text(json.dumps({**json.loads(marker.read_bytes()), "store_format": 13}))
    (source / "config.toml").write_text('mode = "workspace"\n')
    (source / "mcp_servers.toml").write_text('[fixture]\ncommand = "unused-mcp-server"\n')
    for name in (".zero", ".one", ".zero-dev", ".one-dev"):
        root = Path.home() / name
        root.mkdir()
        (root / "fixture").write_text(name)

    with closing(sqlite3.connect(paths.db)) as db, db:
        db.executescript(SCHEMA)
        db.execute("PRAGMA user_version = 13")
        for sid, mode, confinement in (("bridge", "workspace", "workspace-only"),
                                       ("ordinary", "ask", None)):
            log = Log(paths.sessions / f"{sid}.jsonl")
            log.append("session", model="scripted", mode=mode, settings={
                "mode": mode, "workspace": str(tmp_path), "confinement": confinement,
                "thinking_effort": "xhigh",
            })
            log.append("user", text=f"{sid} transcript fixture with mode=ask and network=web", source="cli")
            log.append("assistant", entries=(entries.make(
                "text", origin="model", fields={"text": "Saved answer."},
            ),))
            end = log.append("turn_end", outcome="answered", answer="Saved answer.")
            db.execute(
                "INSERT INTO sessions (id, title, source, model, mode, workspace, confinement, network, "
                "state, created_at, updated_at, end_seq, log_seq) "
                "VALUES (?, ?, 'cli', 'scripted', ?, ?, ?, ?, 'idle', 1, 1, ?, ?)",
                (sid, f"Renamed {sid}", mode, str(tmp_path), confinement, "off" if confinement else "web", end.seq, end.seq),
            )

    @contextmanager
    def checkout(ref, repo):
        # Use the actual baseline source without writing linked-worktree metadata.
        assert ref == "5d8a8034"
        assert repo == home_copy_check.TREE
        archive = subprocess.check_output(["git", "-C", str(lab_dir.parents[1]), "archive", ref, "agents/zero/src"])
        baseline = tmp_path / "baseline"
        baseline.mkdir()
        with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
            tar.extractall(baseline, filter="data")
        yield baseline

    seen = []

    def serve_copy(copy, scratch):
        assert len(list(copy.glob(".backup-*"))) == 1
        assert (scratch / "mcp_servers.toml").is_file()
        assert not (copy / "mcp_servers.toml").exists()
        migrated = Paths(copy)
        with closing(sqlite3.connect(migrated.db)) as db:
            assert db.execute("PRAGMA user_version").fetchone() == (18,)
        with in_process_server(migrated, [], monkeypatch):
            connection = Connection(migrated)
            reading = home_copy_check.read_sessions(
                lambda name, **fields: connection.call({"message": name, **fields}),
            )
        _, listed, _, searched = reading
        assert {row["id"]: (row["mode"], row["network"]) for row in listed} == {
            "bridge": ("workspace", "off"), "ordinary": ("workspace", "on"),
        }
        assert searched == {"bridge": 1, "ordinary": 1}
        seen.append(copy)
        return reading

    monkeypatch.syspath_prepend(str(lab_dir / "scripts"))
    from protected_homes import protected_paths, snapshot_homes

    homes = (*protected_paths(Path.home(), None), source)
    original = snapshot_homes(homes)
    monkeypatch.setattr(home_copy_check, "git_worktree", checkout)
    monkeypatch.setattr(home_copy_check, "served", serve_copy)
    assert main(["--home", str(source), "--against", "5d8a8034"]) == 0
    assert snapshot_homes(homes) == original
    copy, = seen
    assert not copy.parent.exists()
    receipt = capsys.readouterr().out
    assert "baseline 5d8a8034 read the copy" in receipt
    assert "session permissions and bridge pins match their expected values" in receipt
    assert "all four protected homes are unchanged, by hash" in receipt


def test_resolve_source_tree_handles_current_and_legacy_layouts(tmp_path):
    standalone = tmp_path / "standalone"
    marker = standalone / "server/main.py"
    marker.parent.mkdir(parents=True)
    marker.touch()
    assert resolve_source_tree(standalone) == standalone

    modern = tmp_path / "modern"
    (modern / "agents/zero/src/server").mkdir(parents=True)
    (modern / "agents/zero/src/server/main.py").write_text("")
    assert resolve_source_tree(modern, Path("agents/zero/src")) == (
        modern / "agents/zero/src"
    )

    legacy = tmp_path / "legacy"
    (legacy / "agents/v7/server").mkdir(parents=True)
    (legacy / "agents/v7/server/main.py").write_text("")
    assert resolve_source_tree(legacy, Path("agents/zero/src")) == (
        legacy / "agents/v7"
    )

    with pytest.raises(RuntimeError, match="no ZERO source tree"):
        resolve_source_tree(tmp_path / "empty", Path("agents/zero/src"))


def test_model_reading_keeps_notice_tool_evidence():
    from core import replay
    from sessions.entries import build_record

    stamp = "2026-11-17T06:20:00-05:00"
    summary = "Job 1 finished: `echo ok`."
    full = f"{summary} Last output:\nok"
    header = build_record(1, "session", recorded_at=stamp, fields={"system_prompt": "sys"})
    notice = build_record(2, "user", recorded_at=stamp, fields={
        "source": "job", "summary": summary, "text": full,
    })
    messages = model_reading(replay.replay([header, notice]))
    assert messages[0] == {"role": "system", "content": "sys"}
    assert messages[1]["role"] == "user"
    assert "Last output:\nok" in messages[1]["content"]


def test_independent_reader_detects_candidate_message_changes(paths, tmp_path, monkeypatch):
    from server.main import build_runtime
    from sessions.log import Log

    runtime = build_runtime(paths, model="scripted", mcp_servers=None)
    try:
        log = Log(paths.sessions / "saved.jsonl")
        log.append("session", model="scripted", mode="workspace", settings={"workspace": str(tmp_path)})
        log.append("user", text="Inspect the repo.", source="cli")
        log.append("user", text="Run check.", source="mcp",
                   actor={"kind": "caller", "id": "one", "label": "O.N.E."})
        runtime.adopt_logs()
    finally:
        runtime.store.close()
    baseline = home_copy_check.baseline_reading(
        None, paths.home, tmp_path, python=home_copy_check.sys.executable, source=home_copy_check.TREE,
    )
    candidate = home_copy_check.new_reading(paths.home)
    messages = baseline["saved"]["model_reads"]
    assert messages == candidate["saved"]["model_reads"]
    assert "Inspect the repo." in str(messages) and "O.N.E." in str(messages)
    monkeypatch.setattr(home_copy_check, "model_reading", lambda entries: [{"role": "user", "content": "changed"}])
    assert home_copy_check.new_reading(paths.home)["saved"]["model_reads"] != messages
