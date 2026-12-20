"""An agent's extra checkouts coexist with a human lease and survive index reconstruction."""

from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
import json
import shutil

import pytest

from apps.cli import commands
from core import entries, tools
from dev.evalkit.scripted import ScriptedModel
from server import rebuild
from server.services import Refused
from test_runtime import log_of, send, run_until_idle
from test_session_control_7182b import _build_full_runtime
from test_worktree_server import _git, _init_repo


@pytest.fixture
def owner(paths, tmp_path, request):
    repo = tmp_path / "repo"
    _init_repo(repo)
    if getattr(request, "param", None) == "borrow_beta":
        _git(repo, "branch", "beta")
    model = ScriptedModel([{"tools": [
        ("worktrees", {"action": "create", "branch": name}) for name in ("alpha", "beta")
    ]}, {"content": "done"}])
    runtime = _build_full_runtime(paths, repo, {"default": model})
    try:
        sid = send(runtime, "Compare", workspace=str(repo), mode="workspace")["session"]
        run_until_idle(runtime)
        service = runtime.services["worktrees"]
        checkouts = sorted(Path(meta["path"]) for meta in service.owned_checkouts([sid]))
        assert len(checkouts) == 2
        yield runtime, sid, service, checkouts
    finally:
        runtime.stop(2)


@pytest.mark.parametrize("missing", [False, True])
def test_delete_reserves_and_removes_all_additional_checkouts(owner, missing):
    runtime, sid, service, (a, b) = owner
    if missing:
        shutil.rmtree(b)
    else:
        (b / "draft").write_text("keep")
        with pytest.raises(Refused, match="uncommitted"):
            runtime.delete(sid)
        assert a.is_dir() and b.is_dir()
        (b / "draft").unlink()
    runtime.delete(sid)
    assert not a.exists() and not b.exists()
    assert not runtime.store.session(sid) and not service.owned_checkouts([sid])
    assert not service._cleaned_paths and not service._retired_paths


def test_cleanup_all_preflights_before_force_and_allows_workspace_move(owner, paths, tmp_path):
    runtime, sid, service, (a, b) = owner
    (b / "draft").write_text("keep")
    with pytest.raises(Refused, match="uncommitted"):
        service.cleanup_worktree_message({"session": sid})
    assert a.is_dir() and b.is_dir()
    shutil.rmtree(a)
    claims = []
    request = {"session": sid, "force": True}
    result = service.cleanup_worktree_message(request, claim=lambda: claims.append(1))
    assert claims == [1] and result["cleaned"] and not b.exists()
    assert service.cleanup_worktree_message(request) == result
    records = log_of(paths, sid)
    query = "SELECT * FROM session_worktrees WHERE session=? ORDER BY path"
    rows = runtime.store.query(query, sid)
    assert len(rows) == 2 and all(r["cleaned_at"] and r["additional"] for r in rows)
    runtime.store.rebuild(sid, rebuild.kernel_rows(records), records,
                          [component.rebuild for component in runtime.services.values()])
    assert runtime.store.query(query, sid) == rows
    assert not runtime.harness(sid).tool_context["sandbox"].managed_worktrees
    target = tmp_path / "target"
    target.mkdir()
    runtime.set_session(sid, workspace=str(target))
    assert runtime.store.session(sid)["workspace"] == str(target)


def test_locked_additional_checkout_prevents_partial_cleanup(owner):
    runtime, sid, service, (a, b) = owner
    lock = Path(service._row_by_path(str(b))["admin_dir"]) / "locked"
    lock.touch()
    with pytest.raises(Refused, match="locked"):
        service.cleanup_worktree_message({"session": sid, "force": True})
    assert a.is_dir() and b.is_dir()
    lock.unlink()
    runtime.delete(sid)


@pytest.mark.parametrize("remove_alpha", [True, False])
def test_cleanup_receipt_covers_only_this_batch_even_after_rebuild(owner, paths, remove_alpha):
    runtime, sid, service, _ = owner
    locations = {item["branch"]: item["path"] for item in service.owned_checkouts([sid])}
    if remove_alpha:
        session = runtime.harness(sid)
        session.log.lock.acquire()
        try:
            service.operate(sid, session, "remove", path=locations["alpha"])
        finally:
            session.log.lock.release()
    request = {"session": sid, "keep_branch": True}
    receipt = service.cleanup_worktree_message(request)
    if remove_alpha:
        assert receipt["branch"] == "beta" and receipt["branch_kept"] is True
        assert receipt["path"] == locations["beta"]
    else:
        assert {row["branch"]: row["path"] for row in receipt["worktrees"]} == locations
        assert all(row["branch_kept"] for row in receipt["worktrees"])
    records = log_of(paths, sid)
    runtime.store.rebuild(sid, rebuild.kernel_rows(records), records,
                          [component.rebuild for component in runtime.services.values()])
    assert service.cleanup_worktree_message(request) == receipt
    assert log_of(paths, sid) == records
    client = SimpleNamespace(
        sessions=lambda: [{"id": sid}],
        cleanup_worktree=lambda session, **options: service.cleanup_worktree_message(
            {"session": session, **options}
        ),
    )
    output = []
    assert commands.run(["session", "cleanup-worktree", sid, "--keep-branch"],
                        client, out=output.append) == 0
    text = "\n".join(output)
    assert text.count("branch beta kept") == 1
    assert text.count("alpha") == text.count("branch alpha kept") == int(not remove_alpha)


def test_agent_close_removes_additional_checkouts_before_archive(owner):
    runtime, sid, service, checkouts = owner
    agents = runtime.services["agents"]
    request = {"agent_id": sid, "close": True}
    (checkouts[1] / "draft").write_text("keep")
    with pytest.raises(Refused, match="uncommitted"):
        agents.stop_agent("", request, None, "stop")
    assert not runtime.store.session(sid)["archived"] and all(p.exists() for p in checkouts)
    agents.stop_agent("", {**request, "discard_changes": True}, None, "discard")
    assert runtime.store.session(sid)["archived"]
    assert not service.owned_checkouts([sid]) and not any(p.exists() for p in checkouts)


@pytest.mark.parametrize("owner", ["borrow_beta"], indirect=True)
@pytest.mark.parametrize("discard", [False, True])
def test_archive_preserves_borrowed_branch_with_new_commits(owner, discard):
    runtime, sid, service, checkouts = owner
    repo = runtime.store.session(sid)["workspace"]
    rows = {meta["branch"]: meta for meta in service.owned_checkouts([sid])}
    assert rows["alpha"]["created_branch"] and not rows["beta"]["created_branch"]
    beta = Path(rows["beta"]["path"])
    _git(beta, "commit", "--allow-empty", "-m", "unmerged work")
    tip = _git(beta, "rev-parse", "HEAD").stdout.strip()
    if discard:
        (beta / "unfinished").write_text("discard this", encoding="utf-8")
    runtime.services["agents"].stop_agent("", {
        "agent_id": sid, "close": True, "discard_changes": discard,
    }, None, "archive")
    assert runtime.store.session(sid)["archived"]
    assert not any(path.exists() for path in checkouts)
    assert _git(repo, "branch", "--list", "alpha").stdout == ""
    assert _git(repo, "rev-parse", "--verify", "refs/heads/beta").stdout.strip() == tip


def test_shared_additional_checkout_blocks_delete_and_force(owner):
    runtime, sid, service, (a, b) = owner
    other = send(runtime, "Review", workspace=str(b), mode="readOnly")["session"]
    run_until_idle(runtime)
    with pytest.raises(Refused, match="share"):
        runtime.delete(sid)
    with pytest.raises(Refused, match="share"):
        service.cleanup_worktree_message({"session": sid, "force": True})
    assert a.is_dir() and b.is_dir()
    runtime.delete(other)
    runtime.delete(sid)
    assert not a.exists() and not b.exists()


def test_multiple_checkouts_do_not_move_terminal_or_mutate_prefix(paths, tmp_path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    lease = ExitStack()
    created = []
    stamps = []

    class Prototype(ScriptedModel):
        def take(self, *args):
            [sid] = runtime.store.session_ids()
            service = runtime.services["worktrees"]
            session = runtime.state(sid).harness
            stamps.append(session.prefix_mark())
            if not self.calls:
                lease.enter_context(service.lease_checkout(sid, str(repo)))
            if len(self.calls) == 1:
                created.extend(sorted(Path(meta["path"]) for meta in service.owned_checkouts([sid])))
                a, b = map(str, created)
                self.script.extend([
                    {"tools": [("run_command", {"command": "pwd && echo test > change", "cwd": a}),
                               ("write_file", {"path": b + "/other", "content": "new"}),
                               ("edit_file", {"path": b + "/other", "old_string": "new",
                                              "new_string": "edit"})]},
                    {"tools": [("read_file", {"path": b + "/other"}),
                               ("worktrees", {"action": "diff", "path": a}),
                               ("worktrees", {"action": "list"})]},
                    {"tools": [("run_command", {"cwd": a, "command": "echo bad > .git"}),
                               ("worktrees", {"action": "remove", "path": a})]},
                    {"tools": [("worktrees", {"action": "remove", "path": a, "force": True})]},
                    {"content": "done"},
                ])
            return super().take(*args)

    model = Prototype([{"tools": [("worktrees", {"action": "create", "branch": "alpha"}),
                                   ("worktrees", {"action": "create", "branch": "beta"})]}])
    runtime = _build_full_runtime(paths, repo, {"default": model})
    try:
        sid = send(runtime, "Compare two drafts", workspace=str(repo), mode="workspace")["session"]
        run_until_idle(runtime)
        records = log_of(paths, sid)
        results = [r.entry.get("result") for r in records if entries.has(r.entry, "tool_result")]
        assert len(created) == 2 and len(results) == 11, results
        a, b = created
        assert str(a) in results[2] and "Exit code: 0" in results[2]
        assert "edit" in results[5] and (b / "other").read_text() == "edit"
        assert json.loads(results[6])["files"] == ["change"]
        assert len(json.loads(results[7])) == 2
        assert "Exit code: 0" not in results[8]
        assert "uncommitted" in results[9] and not a.exists()
        assert not (repo / "other").exists() and not (repo / "change").exists()
        assert set(stamps) == {records[0].entry.get("prefix_mark")}
        assert runtime.store.session(sid)["workspace"] == str(repo)
        assert tools.has_trait("worktrees", "side_by_side", {"action": "list"})
        assert not tools.has_trait("worktrees", "side_by_side", {"action": "create"})
        query = "SELECT * FROM session_worktrees WHERE session=? ORDER BY path"
        before = runtime.store.query(query, sid)
        assert len(before) == 2 and before[0]["cleaned_at"] and not before[1]["cleaned_at"]
        runtime.store.write(lambda db: db.execute("DELETE FROM session_worktrees"))
        runtime.store.rebuild(sid, rebuild.kernel_rows(records), records,
                              [service.rebuild for service in runtime.services.values()])
        assert runtime.store.query(query, sid) == before
        reopened = runtime.harness(sid)
        assert [wt.path for wt in reopened.tool_context["sandbox"].managed_worktrees] == [b]
    finally:
        lease.close()
        runtime.stop(2)


def test_read_only_session_cannot_create_checkouts(paths, tmp_path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    model = ScriptedModel([{"tools": [("worktrees", {"action": "create"})]}, {"content": "ok"}])
    runtime = _build_full_runtime(paths, repo, {"default": model})
    try:
        sid = send(runtime, "Read", workspace=str(repo), mode="readOnly")["session"]
        run_until_idle(runtime)
        records = log_of(paths, sid)
        [text] = [r.entry.get("result") for r in records if entries.has(r.entry, "tool_result")]
        assert "restricted" in text
        assert not runtime.store.query("SELECT * FROM session_worktrees")
    finally:
        runtime.stop(2)
