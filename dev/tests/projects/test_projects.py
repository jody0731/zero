"""Tests for explicit Projects, linked-worktree resolution, rebuild durability, and project grants."""

import json
import os
import stat
import subprocess
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

import assembly
import paths as zero_paths
from client.connection import Connection
from components.permissions import grants as remember
from components.permissions.grants import PROJECT_REMARK, SAVED_REMARK, SESSION_REMARK
from components.projects import store as project_store
from components.projects.entries import SESSION_PROJECT_SET_TYPE
from core import entries
from core.asking import PROJECT, choices
from dev import rows_check
from dev.evalkit.scripted import ScriptedModel
from helpers import ASK_ALL, attach_ask_when
from server.admission import Message
from server.main import build_runtime
from server.services import Refused
from test_park import go
from test_server import server


def _init_git_repo(repo_dir):
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", str(repo_dir)], check=True)
    subprocess.run(["git", "-C", str(repo_dir), "config", "user.name", "Test"], check=True)
    subprocess.run(
        ["git", "-C", str(repo_dir), "config", "user.email", "t@example.test"], check=True,
    )
    (repo_dir / "frontend").mkdir()
    (repo_dir / "frontend" / "app.txt").write_text("front\n")
    (repo_dir / "backend").mkdir()
    (repo_dir / "backend" / "api.txt").write_text("back\n")
    subprocess.run(["git", "-C", str(repo_dir), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo_dir), "commit", "-q", "-m", "init"], check=True)


def _runtime_with_real_workspaces(paths, models, *, ask_when=None, consent=None):
    """Build a full server runtime whose sessions use each session's own workspace."""
    def make_session(sid, info, log=None, ask=None):
        session = assembly.server_session(
            paths,
            sid,
            info,
            log=log,
            ask=ask,
            client=models[info["title"]],
            instructions=None,
            workspace_writes=True,
        )
        if ask_when is not None:
            attach_ask_when(session, ask_when)
        return session

    extra = {"make_consent": (lambda _model: consent)} if consent is not None else {}
    return build_runtime(paths, make_session, model="scripted", **extra)


# ------------------------------------------------------- store & resolution


def test_projects_json_atomic_mode_0600_validation_and_unknown_key_preservation(tmp_path):
    pfile = tmp_path / "projects.json"
    root_a = tmp_path / "alpha"
    root_a.mkdir()
    alias_a = tmp_path / "alpha-link"
    alias_a.symlink_to(root_a)

    # Filesystem root `/` is rejected.
    with pytest.raises(ValueError, match="filesystem root"):
        project_store.add_project(pfile, "/")
    # Relative path and missing folder are rejected.
    with pytest.raises(ValueError, match="absolute"):
        project_store.add_project(pfile, "relative/path")
    with pytest.raises(ValueError, match="does not exist"):
        project_store.add_project(pfile, str(tmp_path / "missing"))

    added = project_store.add_project(pfile, str(root_a), name="Alpha")
    assert added.project_id.startswith("proj_")
    assert added.name == "Alpha"
    assert added.root == os.path.realpath(root_a)
    assert stat.S_IMODE(pfile.stat().st_mode) == 0o600
    raw = json.loads(pfile.read_text(encoding="utf-8"))
    assert raw[zero_paths.FILE_FORMAT_KEY] == project_store.FILE_FORMAT

    # Duplicate canonical realpath (including via symlink alias) is rejected.
    with pytest.raises(ValueError, match="already exists"):
        project_store.add_project(pfile, str(root_a))
    with pytest.raises(ValueError, match="already exists"):
        project_store.add_project(pfile, str(alias_a))

    # Unknown top-level keys survive updates (forward compatibility).
    raw["future_field"] = {"keep": True}
    pfile.write_text(json.dumps(raw), encoding="utf-8")
    renamed = project_store.rename_project(pfile, added.project_id, "Alpha Two")
    assert renamed.name == "Alpha Two"
    saved_after = json.loads(pfile.read_text(encoding="utf-8"))
    assert saved_after["future_field"] == {"keep": True}

    # Project removal atomically deletes project_grants too.
    gid = project_store.save_project_grant(
        pfile, added.project_id, {"tool": "run_command", "prefixes": ["echo"]},
    )
    assert gid and len(project_store.read_project_grants(pfile, added.project_id)) == 1
    project_store.remove_project(pfile, added.project_id)
    assert project_store.read_projects(pfile) == {}
    assert project_store.read_project_grants(pfile, added.project_id) == []
    assert json.loads(pfile.read_text(encoding="utf-8"))["project_grants"] == {}


def test_resolve_project_deepest_root_linked_worktree_vs_sibling_and_unassigned(tmp_path):
    pfile = tmp_path / "projects.json"
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    worktree = tmp_path / "repo-wt1"
    subprocess.run(
        ["git", "-C", str(repo), "worktree", "add", "-q", "-b", "wt-branch", str(worktree)],
        check=True,
    )
    outside = tmp_path / "outside"
    outside.mkdir()

    # Register Project at repo/frontend (NOT repo root).
    proj_front = project_store.add_project(pfile, str(repo / "frontend"), name="Frontend")
    projects = project_store.read_projects(pfile)

    # Direct containment and nested subdirectory match.
    nested = repo / "frontend" / "src"
    nested.mkdir()
    assert project_store.resolve_project_for_path(str(repo / "frontend"), projects) == proj_front.project_id
    assert project_store.resolve_project_for_path(str(nested), projects) == proj_front.project_id

    # Sibling directory inside the SAME checkout MUST NOT match.
    assert project_store.resolve_project_for_path(str(repo / "backend"), projects) is None

    # Genuine linked worktree matches the mapped frontend subpath ONLY.
    wt_front_sub = worktree / "frontend" / "components"
    wt_front_sub.mkdir(parents=True)
    assert project_store.resolve_project_for_path(str(worktree / "frontend"), projects) == proj_front.project_id
    assert project_store.resolve_project_for_path(str(wt_front_sub), projects) == proj_front.project_id
    assert project_store.resolve_project_for_path(str(worktree / "backend"), projects) is None

    # Deepest canonical root wins when nested Projects exist.
    proj_repo = project_store.add_project(pfile, str(repo), name="Monorepo")
    projects = project_store.read_projects(pfile)
    assert project_store.resolve_project_for_path(str(nested), projects) == proj_front.project_id
    assert project_store.resolve_project_for_path(str(repo / "backend"), projects) == proj_repo.project_id
    assert project_store.resolve_project_for_path(str(wt_front_sub), projects) == proj_front.project_id
    assert project_store.resolve_project_for_path(str(worktree / "backend"), projects) == proj_repo.project_id

    # Unrelated directory falls back to None (Unassigned) without auto-creating a Project.
    assert project_store.resolve_project_for_path(str(outside), projects) is None
    assert len(project_store.read_projects(pfile)) == 2


# ----------------------------------------- durability, rebuild, fork, watch


def test_update_keeps_unprojected_project_assignment_for_boot(paths, tmp_path, update_interrupted_home):
    model = ScriptedModel([{"content": "Ready."}])
    runtime = _runtime_with_real_workspaces(paths, {"task": model})
    runtime.start()
    try:
        service = runtime.services["projects"]
        project = service.add_project_message({"root": str(tmp_path), "name": "Target"})["project"]
        sid = runtime.admit(Message("first", "task", source="cli", workspace=str(tmp_path),
                                    project_id=None, project_id_explicit=True))["session"]
        assert runtime.wait(timeout=5)
        seq = runtime.store.session(sid)["log_seq"]
        service.set_session_project(sid, project["project_id"])
        assert runtime.read_records(sid)[-1].entry.type == SESSION_PROJECT_SET_TYPE
        runtime.store.update_session(sid, log_seq=seq)
        runtime.store.write(lambda db: db.execute(
            "UPDATE session_projects SET project_id = NULL WHERE session = ?", (sid,),
        ))
    finally:
        runtime.stop()
        runtime.store.close()

    update_interrupted_home()
    for _ in range(2):
        boot = _runtime_with_real_workspaces(paths, {"task": model})
        boot.start()
        try:
            assert boot.services["projects"].project_id_for(sid) == project["project_id"]
            assert boot.store.session(sid)["log_seq"] == seq + 1
            assert len(model.calls) == 1
        finally:
            boot.stop()
            boot.store.close()


def test_idle_project_set_header_binding_sqlite_delete_rebuild_and_rows_check(paths, tmp_path):
    root_a = tmp_path / "proj-a"
    root_b = tmp_path / "proj-b"
    other = tmp_path / "other"
    for folder in (root_a, root_b, other):
        folder.mkdir()

    models = {
        "explicit-unassign": ScriptedModel([{"content": "ok 1"}, {"content": "ok 2"}]),
        "explicit-proj": ScriptedModel([{"content": "ok p"}]),
        "implicit-proj": ScriptedModel([{"content": "ok imp"}]),
    }
    runtime = _runtime_with_real_workspaces(paths, models)
    runtime.start()
    try:
        psvc = runtime.services["projects"]
        proj_a = psvc.add_project_message({"root": str(root_a), "name": "A"})["project"]
        proj_b = psvc.add_project_message({"root": str(root_b), "name": "B"})["project"]

        # 1. Idle unlogged session inside root_a explicitly unassigned -> NO seq-1 log written.
        sid_un = runtime.start_session({
            "title": "explicit-unassign", "source": "cli", "workspace": str(root_a),
        })
        psvc.set_session_project(sid_un, None)
        assert not (paths.sessions / f"{sid_un}.jsonl").exists()
        assert psvc.project_id_for(sid_un) is None

        # Turn 1 writes header carrying project_binding: {"project_id": None, "explicit": True}.
        runtime.admit(Message(uuid4().hex, "hello", session=sid_un, source="cli"))
        assert runtime.wait(timeout=5)
        header = runtime.read_header(sid_un)
        assert header is not None
        assert header.entry.get("row")["project_binding"] == {
            "project_id": None, "explicit": True,
        }
        # Explicit unassignment survives session/set(workspace=root_b).
        runtime.set_session(sid_un, workspace=str(root_b))
        assert psvc.project_id_for(sid_un) is None

        # 2. session/send with project_id defaults workspace to project.root.
        ack = runtime.admit(Message(
            uuid4().hex, "explicit-proj", source="cli",
            project_id=proj_a["project_id"], project_id_explicit=True,
        ))
        sid_p = ack["session"]
        assert runtime.wait(timeout=5)
        assert runtime.store.session(sid_p)["workspace"] == os.path.realpath(root_a)
        assert psvc.project_id_for(sid_p) == proj_a["project_id"]

        # Reassign logged session to proj_b -> appends projects/session_set entry.
        psvc.set_session_project(sid_p, proj_b["project_id"])
        assert psvc.project_id_for(sid_p) == proj_b["project_id"]
        assert any(
            rec.entry.type == SESSION_PROJECT_SET_TYPE
            and rec.entry.get("project_id") == proj_b["project_id"]
            for rec in runtime.read_records(sid_p)
        )

        # 3. Implicit workspace-matched session.
        sid_imp = runtime.admit(Message(
            uuid4().hex, "implicit-proj", source="cli", workspace=str(root_a),
        ))["session"]
        assert runtime.wait(timeout=5)
        assert psvc.project_id_for(sid_imp) == proj_a["project_id"]

        # Save a project grant on proj_b to verify grant survival across DB wipe.
        gid = psvc.save_grant(proj_b["project_id"], {"tool": "run_command", "prefixes": ["echo"]})
        assert gid is not None

        # Verify session/list filtering by project_id and "unassigned".
        assert [r["id"] for r in runtime.sessions(project_id=proj_a["project_id"])] == [sid_imp]
        assert [r["id"] for r in runtime.sessions(project_id=proj_b["project_id"])] == [sid_p]
        assert [r["id"] for r in runtime.sessions(project_id="unassigned")] == [sid_un]

        # rows_check.differences must be completely empty.
        assert rows_check.differences(
            paths, lambda copy_paths: _runtime_with_real_workspaces(copy_paths, models),
        ) == []
    finally:
        runtime.stop()
        runtime.store.close()

    # True state.sqlite delete + rebuild survival!
    for suffix in ("", "-wal", "-shm"):
        Path(f"{paths.db}{suffix}").unlink(missing_ok=True)

    rebuilt = _runtime_with_real_workspaces(paths, models)
    rebuilt.start()
    try:
        psvc2 = rebuilt.services["projects"]
        assert len(psvc2.list_projects_message({})["projects"]) == 2
        assert psvc2.project_id_for(sid_un) is None
        assert psvc2.project_id_for(sid_p) == proj_b["project_id"]
        assert psvc2.project_id_for(sid_imp) == proj_a["project_id"]
        assert len(psvc2.project_grants(proj_b["project_id"])) == 1
        assert [r["id"] for r in rebuilt.sessions(project_id=proj_b["project_id"])] == [sid_p]
        assert [r["id"] for r in rebuilt.sessions(project_id="unassigned")] == [sid_un]
    finally:
        rebuilt.stop()
        rebuilt.store.close()


def test_fork_copied_through_isolation_survives_sqlite_rebuild(paths, tmp_path):
    root_a = tmp_path / "a"
    root_b = tmp_path / "b"
    root_c = tmp_path / "c"
    for folder in (root_a, root_b, root_c):
        folder.mkdir()

    models = {"parent-fork": ScriptedModel([{"content": "done"}])}
    runtime = _runtime_with_real_workspaces(paths, models)
    runtime.start()
    try:
        psvc = runtime.services["projects"]
        proj_a = psvc.add_project_message({"root": str(root_a), "name": "A"})["project"]
        proj_b = psvc.add_project_message({"root": str(root_b), "name": "B"})["project"]
        proj_c = psvc.add_project_message({"root": str(root_c), "name": "C"})["project"]

        parent_sid = runtime.admit(Message(
            uuid4().hex, "parent-fork", source="cli", workspace=str(root_a),
        ))["session"]
        assert runtime.wait(timeout=5)
        # Parent explicitly switches to proj_a, then forks, then diverges.
        psvc.set_session_project(parent_sid, proj_a["project_id"])
        fork_reply = runtime.fork(parent_sid)
        child_sid = fork_reply["session"]["id"]
        assert fork_reply["session"]["project_id"] == proj_a["project_id"]

        # Child moves to proj_b while parent moves to proj_c.
        psvc.set_session_project(child_sid, proj_b["project_id"])
        psvc.set_session_project(parent_sid, proj_c["project_id"])
        assert psvc.project_id_for(child_sid) == proj_b["project_id"]
        assert psvc.project_id_for(parent_sid) == proj_c["project_id"]

        # Also fork a child that explicitly unassigns itself; parent's copied records <= copied_through are ignored.
        child2 = runtime.fork(parent_sid)["session"]["id"]
        psvc.set_session_project(child2, None)
        assert psvc.project_id_for(child2) is None
    finally:
        runtime.stop()
        runtime.store.close()

    for suffix in ("", "-wal", "-shm"):
        Path(f"{paths.db}{suffix}").unlink(missing_ok=True)

    rebuilt = _runtime_with_real_workspaces(paths, models)
    rebuilt.start()
    try:
        psvc2 = rebuilt.services["projects"]
        assert psvc2.project_id_for(parent_sid) == proj_c["project_id"]
        assert psvc2.project_id_for(child_sid) == proj_b["project_id"]
        assert psvc2.project_id_for(child2) is None
    finally:
        rebuilt.stop()
        rebuilt.store.close()


def test_interrupted_project_removal_never_leaves_dangling_refs_and_watch_list_updates(
    server, paths, tmp_path,
):
    root = tmp_path / "proj"
    root.mkdir()
    conn = Connection(paths, source="cli")
    proj = conn.add_project(root, name="WatchProj")
    pid = proj["project_id"]
    sid = conn.start("S1", mode="workspace", network="on", project_id=pid)["session"]

    # Watch list filtered by project_id receives remove diff when project is removed.
    with conn.watch_list(archived=False, project_id=pid) as stream:
        first = next(iter(stream))
        assert [r["id"] for r in first["sessions"]] == [sid]
        conn.remove_project(pid)
        diff = next(iter(stream))
        assert diff.get("remove") == [sid]

    rows = conn.sessions(project_id="unassigned")
    assert any(r["id"] == sid and r["project_id"] is None for r in rows)

    # Simulate an interrupted removal: add proj2, bind session, then remove from projects.json directly.
    proj2 = conn.add_project(root, name="Interrupted")
    pid2 = proj2["project_id"]
    conn.set_session_project(sid, pid2)
    assert conn.sessions(project_id=pid2)[0]["id"] == sid
    project_store.save_project_grant(
        paths.projects, pid2, {"tool": "run_command", "prefixes": ["echo"]},
    )
    # Remove only from projects.json (leaving stale row in SQLite session_projects).
    project_store.remove_project(paths.projects, pid2)
    psvc = server.runtime.services["projects"]
    assert psvc.project_id_for(sid) is None
    assert psvc.project_grants(pid2) == []
    # Boot begin() normalizes the stale SQLite row cleanly.
    psvc.begin()
    stale = server.runtime.store.query(
        "SELECT project_id FROM session_projects WHERE session = ?", sid,
    )
    assert stale == [{"project_id": None}]


# ------------------------------------ "Allow in this project" & ceiling proofs


def test_project_grants_precedence_live_revocation_and_unassigned_omission(paths, tmp_path):
    root_a = tmp_path / "proj-a"
    root_b = tmp_path / "proj-b"
    unassigned_dir = tmp_path / "loose"
    for folder in (root_a, root_b, unassigned_dir):
        folder.mkdir()

    def bash_call(cmd):
        return {"tools": [("run_command", {"command": cmd})]}

    models = {
        "unassigned": ScriptedModel([bash_call("echo hi"), {"content": "done"}]),
        "session-a1": ScriptedModel([
            bash_call("echo one"),
            {"content": "a1 done"},
            bash_call("echo two"),
            {"content": "a1 second"},
        ]),
        "session-a2": ScriptedModel([
            bash_call("echo three"),
            {"content": "a2 done"},
        ]),
        "session-b": ScriptedModel([
            bash_call("echo four"),
            {"content": "b done"},
        ]),
    }
    runtime = _runtime_with_real_workspaces(paths, models, ask_when=ASK_ALL)
    runtime.start()
    try:
        psvc = runtime.services["projects"]
        perm = runtime.services["permissions"]
        proj_a = psvc.add_project_message({"root": str(root_a), "name": "A"})["project"]
        proj_b = psvc.add_project_message({"root": str(root_b), "name": "B"})["project"]

        # Unassigned session MUST NOT offer "project".
        sid_un = runtime.admit(Message(
            uuid4().hex, "unassigned", source="cli", mode="workspace", workspace=str(unassigned_dir),
        ))["session"]
        go(runtime)
        ask_un = runtime.store.open_ask(sid_un)
        assert ask_un is not None
        assert PROJECT not in json.loads(ask_un["choice_labels"])

        # Session in Project A offers "project" and saves to projects.json.
        sid_a1 = runtime.admit(Message(
            uuid4().hex, "session-a1", source="cli", mode="workspace", workspace=str(root_a),
        ))["session"]
        go(runtime)
        ask_a1 = runtime.store.open_ask(sid_a1)
        assert ask_a1 is not None
        labels_a1 = json.loads(ask_a1["choice_labels"])
        assert PROJECT in labels_a1
        assert "in this project" in labels_a1[PROJECT]

        runtime.admit(Message(
            uuid4().hex, "allow in project", session=sid_a1, source="cli",
            reply_to=ask_a1["id"], choice=PROJECT,
        ))
        go(runtime)
        listed_grants = perm.grants(sid_a1)
        assert len(listed_grants) == 1
        assert listed_grants[0]["scope"] == PROJECT
        assert listed_grants[0]["project_id"] == proj_a["project_id"]

        # Second session in Project A runs unasked with PROJECT_REMARK!
        sid_a2 = runtime.admit(Message(
            uuid4().hex, "session-a2", source="cli", mode="workspace", workspace=str(root_a),
        ))["session"]
        go(runtime)
        assert runtime.store.open_ask(sid_a2) is None
        a2_results = [
            r.entry for r in runtime.read_records(sid_a2)
            if entries.has(r.entry, "tool_result")
        ]
        assert len(a2_results) == 1 and a2_results[0].get("ran") is True
        assert PROJECT_REMARK.format(what="`echo` commands") in a2_results[0].get("result")

        # Session in Project B does NOT inherit Project A's grant and still parks.
        sid_b = runtime.admit(Message(
            uuid4().hex, "session-b", source="cli", mode="workspace", workspace=str(root_b),
        ))["session"]
        go(runtime)
        assert runtime.store.open_ask(sid_b) is not None

        # Live grant revocation via grant/forget affects cached State.harness immediately!
        perm.forget_grant(sid_a1, listed_grants[0]["id"])
        assert perm.grants(sid_a1) == []
        runtime.admit(Message(uuid4().hex, "again", session=sid_a1, source="cli"))
        go(runtime)
        assert runtime.store.open_ask(sid_a1) is not None
    finally:
        runtime.stop()
        runtime.store.close()


def test_grant_precedence_session_over_project_over_global_and_ceilings(tmp_path):
    from sessions.log import Log

    pfile = tmp_path / "projects.json"
    saved_file = tmp_path / "permissions.toml"
    root = tmp_path / "proj"
    root.mkdir()
    proj = project_store.add_project(pfile, str(root), name="Proj")
    grant = {"tool": "run_command", "prefixes": ["echo"]}
    project_store.save_project_grant(pfile, proj.project_id, grant)
    remember.save(saved_file, grant)

    class LiveAdapter:
        def __init__(self, pid):
            self.pid = pid

        def project_id(self):
            return self.pid

        def grants(self, project_id=None):
            pid = self.pid if project_id is None else project_id
            return project_store.read_project_grants(pfile, pid)

    def make_call(tool_name, args, rule, *, tool_context, log):
        from core.tools import normalise
        return SimpleNamespace(
            name=tool_name,
            args=args,
            error=None,
            key=(tool_name, normalise(json.dumps(args))),
            notes={"rule": rule},
            remarks=[],
            turn=SimpleNamespace(session=SimpleNamespace(log=log, tool_context=tool_context)),
        )

    log = Log(tmp_path / "s.jsonl")
    log.append("session", model="m", mode="workspace", settings={"network": "on"})
    adapter = LiveAdapter(proj.project_id)
    ctx = {"network": "on", "project_grants": adapter}
    checker = remember.GrantCheck(saved_file, lambda _turn: False)

    # 1. Project beats global saved grant when both exist (no session grant yet).
    c_proj = make_call(
        "run_command", {"command": "echo hi", "outside_sandbox": True},
        {"rule": "outside_sandbox", "action": "ask", "reason": "outside", "crossing": True},
        tool_context=ctx, log=log,
    )
    checker.before_tool(c_proj)
    assert c_proj.notes["offer_project_id"] == proj.project_id
    assert c_proj.notes["granted"]["scope"] == PROJECT
    checker.approve(c_proj)
    assert PROJECT_REMARK.format(what="`echo` commands") in c_proj.remarks

    # 2. Session beats project when a session grant is added.
    ask_rec = log.append("ask", ask="permission", notes={"offer": grant})
    log.append("answer", ask=ask_rec.entry.id, yes=True, choice="session", source="cli")
    c_sess = make_call(
        "run_command", {"command": "echo hi", "outside_sandbox": True},
        {"rule": "outside_sandbox", "action": "ask", "reason": "outside", "crossing": True},
        tool_context=ctx, log=log,
    )
    checker.before_tool(c_sess)
    assert c_sess.notes["granted"]["scope"] == "session"
    checker.approve(c_sess)
    assert SESSION_REMARK.format(what="`echo` commands") in c_sess.remarks

    # 3. Global saved applies when session has no session grant and is Unassigned.
    log2 = Log(tmp_path / "s2.jsonl")
    log2.append("session", model="m", mode="workspace", settings={"network": "on"})
    c_saved = make_call(
        "run_command", {"command": "echo hi", "outside_sandbox": True},
        {"rule": "outside_sandbox", "action": "ask", "reason": "outside", "crossing": True},
        tool_context={"network": "on", "project_grants": LiveAdapter(None)}, log=log2,
    )
    checker.before_tool(c_saved)
    assert "offer_project_id" not in c_saved.notes
    assert c_saved.notes["granted"]["scope"] == "saved"
    checker.approve(c_saved)
    assert SAVED_REMARK.format(what="`echo` commands") in c_saved.remarks

    # 4. Ceiling proof: writable_paths_narrowed blocks BOTH offer_project_id and project grant match!
    checker_no_saved = remember.GrantCheck(None, lambda _turn: False)
    c_narrow = make_call(
        "run_command", {"command": "echo hi", "outside_sandbox": True},
        {"rule": "outside_sandbox", "action": "ask", "reason": "outside", "crossing": True},
        tool_context={"network": "on", "writable_paths_narrowed": True, "project_grants": adapter},
        log=log2,
    )
    checker_no_saved.before_tool(c_narrow)
    assert "offer_project_id" not in c_narrow.notes
    assert "granted" not in c_narrow.notes
    assert PROJECT not in choices(c_narrow.notes)

    # The fetch tool has no LAN permission to grant.
    fetch = make_call("fetch_url", {"url": "http://127.0.0.1/"}, {}, tool_context=ctx, log=log2)
    assert remember.declared_grant(fetch.name) is None
    assert remember.offer(fetch) is None
    assert not remember.covered([{"tool": "fetch_url", "hosts": ["127.0.0.1"]}], fetch)

    # 6. Ceiling proof: every_mode and requires_user block BOTH offer_project_id and match!
    for flag in ("every_mode", "requires_user"):
        c_priv = make_call(
            "run_command", {"command": "echo hi"},
            {"rule": "outside_sandbox", "action": "ask", "reason": "priv", flag: True},
            tool_context={"network": "on", "project_grants": adapter},
            log=log2,
        )
        checker_no_saved.before_tool(c_priv)
        assert "offer_project_id" not in c_priv.notes
        assert "granted" not in c_priv.notes
        assert PROJECT not in choices(c_priv.notes)


@pytest.mark.parametrize("mode, network", [
    ("readOnly", "on"),
    ("workspace", "on"),
    ("workspace", "off"),
])
def test_project_grant_never_widens_readonly_workspace_or_network_off(
    paths, tmp_path, mode, network,
):
    root = tmp_path / "proj"
    root.mkdir()
    proj = project_store.add_project(paths.projects, str(root), name="Confined")
    project_store.save_project_grant(
        paths.projects, proj.project_id, {"tool": "run_command", "prefixes": ["echo"]},
    )
    project_store.save_project_grant(
        paths.projects, proj.project_id, {"tool": "fetch_url", "hosts": ["127.0.0.1"]},
    )
    if network == "off":
        call_step = {"tools": [("fetch_url", {"url": "http://127.0.0.1/x"})]}
    else:
        call_step = {"tools": [("run_command", {"command": "echo escaped", "outside_sandbox": True})]}

    models = {"ceiling": ScriptedModel([call_step, {"content": "done"}])}
    runtime = _runtime_with_real_workspaces(paths, models)
    runtime.start()
    try:
        sid = runtime.admit(Message(
            uuid4().hex, "ceiling", mode=mode, network=network,
            source="zero" if mode == "workspace" and network == "on" else "cli",
            workspace=str(root),
        ))["session"]
        go(runtime)
        results = [
            r.entry for r in runtime.read_records(sid)
            if entries.has(r.entry, "tool_result")
        ]
        assert len(results) == 1
        assert results[0].get("denied") is True or results[0].get("failed") is True or "Not run" in (results[0].get("result") or "") or "disabled" in (results[0].get("result") or "") or "network" in (results[0].get("result") or "").lower()
    finally:
        runtime.stop()
        runtime.store.close()


def test_human_only_save_and_save_time_revalidation_when_project_changes_while_parked(
    paths, tmp_path,
):
    root_a = tmp_path / "proj-a"
    root_b = tmp_path / "proj-b"
    root_a.mkdir()
    root_b.mkdir()
    bash_call = {"tools": [("run_command", {"command": "echo hi"})]}
    models = {
        "mcp-caller": ScriptedModel([bash_call, {"content": "done"}]),
        "moved-parked": ScriptedModel([bash_call, {"content": "done"}]),
        "removed-parked": ScriptedModel([bash_call, {"content": "done"}]),
    }
    class ProjectConsent:
        def __init__(self):
            self.seen = []

        def decide(self, asked, reply):
            self.seen.append((asked, reply))
            return {"yes": True, "choice": PROJECT, "reason": "asked for project"}

    consent = ProjectConsent()
    runtime = _runtime_with_real_workspaces(paths, models, ask_when=ASK_ALL, consent=consent)
    runtime.start()
    try:
        psvc = runtime.services["projects"]
        proj_a = psvc.add_project_message({"root": str(root_a), "name": "A"})["project"]
        proj_b = psvc.add_project_message({"root": str(root_b), "name": "B"})["project"]

        # 1. Non-user caller (source="mcp"): picked choice="project" refused at admission,
        # and consent verdict returning "project" MUST NOT write to projects.json!
        sid_mcp = runtime.admit(Message(
            uuid4().hex, "mcp-caller", source="cli", mode="workspace", workspace=str(root_a),
        ))["session"]
        go(runtime)
        ask_mcp = runtime.store.open_ask(sid_mcp)
        with pytest.raises(Refused, match="user client"):
            runtime.admit(Message(
                uuid4().hex, "allow in project", session=sid_mcp, source="mcp",
                reply_to=ask_mcp["id"], choice=PROJECT,
            ))
        runtime.admit(Message(
            uuid4().hex, "yes allow in this project", session=sid_mcp, source="mcp",
            reply_to=ask_mcp["id"],
        ))
        go(runtime)
        assert len(consent.seen) == 1
        assert psvc.project_grants(proj_a["project_id"]) == []

        # 2. Session moved to proj_b while parked -> replying "project" MUST NOT write grant to proj_a!
        sid_move = runtime.admit(Message(
            uuid4().hex, "moved-parked", source="cli", mode="workspace", workspace=str(root_a),
        ))["session"]
        go(runtime)
        ask_move = runtime.store.open_ask(sid_move)
        psvc.set_session_project(sid_move, proj_b["project_id"])
        runtime.admit(Message(
            uuid4().hex, "allow in project", session=sid_move, source="cli",
            reply_to=ask_move["id"], choice=PROJECT,
        ))
        go(runtime)
        assert psvc.project_grants(proj_a["project_id"]) == []
        assert psvc.project_grants(proj_b["project_id"]) == []

        # 3. Project removed while parked -> replying "project" MUST NOT write orphan grant!
        sid_rem = runtime.admit(Message(
            uuid4().hex, "removed-parked", source="cli", mode="workspace", workspace=str(root_a),
        ))["session"]
        go(runtime)
        ask_rem = runtime.store.open_ask(sid_rem)
        psvc.remove_project_message({"project_id": proj_a["project_id"]})
        runtime.admit(Message(
            uuid4().hex, "allow in project", session=sid_rem, source="cli",
            reply_to=ask_rem["id"], choice=PROJECT,
        ))
        go(runtime)
        assert psvc.project_grants(proj_a["project_id"]) == []
        assert json.loads(paths.projects.read_text(encoding="utf-8"))["project_grants"] == {}
    finally:
        runtime.stop()
        runtime.store.close()


def test_existing_session_refuses_explicit_project_id_and_null(paths, tmp_path):
    root_a = tmp_path / "proj-a"
    root_a.mkdir()
    models = {"existing": ScriptedModel([{"content": "ok"}])}
    runtime = _runtime_with_real_workspaces(paths, models)
    runtime.start()
    try:
        psvc = runtime.services["projects"]
        proj_a = psvc.add_project_message({"root": str(root_a), "name": "A"})["project"]
        sid = runtime.admit(Message(
            uuid4().hex, "existing", source="cli", workspace=str(root_a),
        ))["session"]
        assert runtime.wait(timeout=5)
        with pytest.raises(Refused, match="session/project_set"):
            runtime.admit(Message(
                uuid4().hex, "follow up with id", session=sid, source="cli",
                project_id=proj_a["project_id"], project_id_explicit=True,
            ))
        with pytest.raises(Refused, match="session/project_set"):
            runtime.admit(Message(
                uuid4().hex, "follow up with null", session=sid, source="cli",
                project_id=None, project_id_explicit=True,
            ))
    finally:
        runtime.stop()
        runtime.store.close()


def test_concurrent_project_remove_and_session_project_set_serialized_no_dangling_id(
    paths, tmp_path,
):
    models = {"race-session": ScriptedModel([{"content": "ok"}])}
    runtime = _runtime_with_real_workspaces(paths, models)
    runtime.start()
    try:
        psvc = runtime.services["projects"]
        sid = runtime.admit(Message(
            uuid4().hex, "race-session", source="cli", workspace=str(tmp_path),
        ))["session"]
        assert runtime.wait(timeout=5)

        for index in range(6):
            root = tmp_path / f"race-{index}"
            root.mkdir()
            pid = psvc.add_project_message({"root": str(root), "name": f"R{index}"})["project"]["project_id"]
            barrier = threading.Barrier(2)
            outcomes = {}

            def do_remove():
                barrier.wait()
                outcomes["remove"] = psvc.remove_project_message({"project_id": pid})

            def do_set():
                barrier.wait()
                try:
                    outcomes["set"] = psvc.set_session_project_message({
                        "session": sid, "project_id": pid,
                    })
                except Refused as exc:
                    outcomes["set_refused"] = str(exc)

            t_rem = threading.Thread(target=do_remove)
            t_set = threading.Thread(target=do_set)
            t_rem.start()
            t_set.start()
            t_rem.join(timeout=5)
            t_set.join(timeout=5)
            assert outcomes["remove"]["removed"] == pid
            assert psvc.project_id_for(sid) is None
            rows = runtime.store.query(
                "SELECT project_id FROM session_projects WHERE session = ?", sid,
            )
            assert not rows or rows[0]["project_id"] is None

        assert rows_check.differences(
            paths, lambda copy_paths: _runtime_with_real_workspaces(copy_paths, models),
        ) == []
    finally:
        runtime.stop()
        runtime.store.close()


def test_session_project_set_during_turn1_startup_window(paths, tmp_path):
    root_a = tmp_path / "proj-a"
    root_a.mkdir()
    in_make_session = threading.Event()
    release_make_session = threading.Event()
    models = {"startup-window": ScriptedModel([{"content": "ok"}])}

    def make_session(sid, info, log=None, ask=None):
        in_make_session.set()
        assert release_make_session.wait(timeout=5)
        return assembly.server_session(
            paths,
            sid,
            info,
            log=log,
            ask=ask,
            client=models[info["title"]],
            instructions=None,
            workspace_writes=True,
        )

    runtime = build_runtime(paths, make_session, model="scripted")
    runtime.start()
    try:
        psvc = runtime.services["projects"]
        proj_a = psvc.add_project_message({"root": str(root_a), "name": "A"})["project"]

        # 1. Timeout case: runner held without header past deadline raises clear retry error.
        stuck_sid = runtime.start_session({
            "title": "startup-window", "source": "cli", "workspace": str(tmp_path),
        })
        stuck_state = runtime.state(stuck_sid)
        with stuck_state.lock:
            stuck_state.runner = object()
        try:
            with pytest.raises(Refused, match="starting its first turn"):
                psvc.set_session_project(
                    stuck_sid, proj_a["project_id"], startup_timeout_seconds=0.05,
                )
        finally:
            with stuck_state.lock:
                stuck_state.runner = None

        # 2. Real Turn-1 startup window: session/project_set waits for seq-1 header then succeeds.
        sid = runtime.start_session({
            "title": "startup-window", "source": "cli", "workspace": str(tmp_path),
        })
        runtime.admit(Message(uuid4().hex, "go", session=sid, source="cli"))
        assert in_make_session.wait(timeout=5)
        assert runtime.read_header(sid) is None

        result = {}

        def assign_during_startup():
            try:
                result["reply"] = psvc.set_session_project(sid, proj_a["project_id"])
            except Exception as exc:
                result["error"] = exc

        worker = threading.Thread(target=assign_during_startup)
        worker.start()
        time.sleep(0.05)
        release_make_session.set()
        worker.join(timeout=5)
        assert not worker.is_alive()
        assert "error" not in result
        assert result["reply"] == {"session": sid, "project_id": proj_a["project_id"]}
        assert runtime.wait(timeout=5)
        assert psvc.project_id_for(sid) == proj_a["project_id"]
        assert any(
            rec.entry.type == SESSION_PROJECT_SET_TYPE
            and rec.entry.get("project_id") == proj_a["project_id"]
            for rec in runtime.read_records(sid)
        )
        assert rows_check.differences(
            paths, lambda copy_paths: _runtime_with_real_workspaces(copy_paths, models),
        ) == []
    finally:
        release_make_session.set()
        runtime.stop()
        runtime.store.close()


def test_fork_uses_single_snapshot_project_binding_across_reassignment_and_rebuild(
    paths, tmp_path, monkeypatch,
):
    """Pausing fork between header write and add_session while parent moves A -> B
    must keep live child and SQLite-rebuilt child identically bound to Project A."""
    root_a = tmp_path / "proj-a"
    root_b = tmp_path / "proj-b"
    root_a.mkdir()
    root_b.mkdir()
    models = {"fork-snap": ScriptedModel([{"content": "ok"}])}
    runtime = _runtime_with_real_workspaces(paths, models)
    runtime.start()
    try:
        psvc = runtime.services["projects"]
        proj_a = psvc.add_project_message({"root": str(root_a), "name": "A"})["project"]
        proj_b = psvc.add_project_message({"root": str(root_b), "name": "B"})["project"]
        psvc.save_grant(proj_a["project_id"], {"tool": "run_command", "prefixes": ["echo"]})
        psvc.save_grant(proj_b["project_id"], {"tool": "run_command", "prefixes": ["ls"]})

        parent = runtime.start_session({
            "title": "fork-snap", "source": "cli", "workspace": str(tmp_path),
            "project_id": proj_a["project_id"],
        })
        runtime.admit(Message(uuid4().hex, "hello", session=parent, source="cli"))
        assert runtime.wait(timeout=5)

        original_add_session = runtime.store.add_session
        moved = []

        def intercept_add_session(sid, row, rows_beside=None):
            if row.get("parent") == parent and not moved:
                moved.append(sid)
                # Move parent A -> B AFTER child's fork header was written, BEFORE add_session.
                psvc.set_session_project(parent, proj_b["project_id"])
            return original_add_session(sid, row, rows_beside)

        monkeypatch.setattr(runtime.store, "add_session", intercept_add_session)
        child = runtime.fork(parent)["session"]["id"]
        assert moved == [child]
        assert psvc.project_id_for(parent) == proj_b["project_id"]
        assert psvc.project_id_for(child) == proj_a["project_id"]
        child_header = runtime.read_header(child).entry.get("row")
        assert child_header["project_binding"] == {
            "project_id": proj_a["project_id"], "explicit": True,
        }
        live_grants = runtime.services["permissions"].grants(child)
        assert any(g["project_id"] == proj_a["project_id"] for g in live_grants)
    finally:
        runtime.stop()
        runtime.store.close()

    # Delete state.sqlite completely and rebuild from logs -> exact same binding & grants.
    for suffix in ("", "-wal", "-shm"):
        Path(f"{paths.db}{suffix}").unlink(missing_ok=True)
    rebuilt = _runtime_with_real_workspaces(paths, models)
    rebuilt.start()
    try:
        assert rebuilt.services["projects"].project_id_for(child) == proj_a["project_id"]
        rebuilt_grants = rebuilt.services["permissions"].grants(child)
        assert any(g["project_id"] == proj_a["project_id"] for g in rebuilt_grants)
        assert not any(g["project_id"] == proj_b["project_id"] for g in rebuilt_grants)
    finally:
        rebuilt.stop()
        rebuilt.store.close()


def test_removing_nested_project_pins_implicit_sessions_unassigned_across_crash_and_rebuild(
    paths, tmp_path, monkeypatch,
):
    """Removing nested Project B inside A pins implicitly matched sessions to explicit
    Unassigned before removing B, so neither live removal nor interrupted removal +
    true SQLite rebuild falls back to A's grants."""
    root_a = tmp_path / "outer"
    root_b = root_a / "inner"
    root_b.mkdir(parents=True)
    models = {
        "implicit-logged": ScriptedModel([{"content": "ok"}]),
        "implicit-crashed": ScriptedModel([{"content": "ok"}]),
    }
    runtime = _runtime_with_real_workspaces(paths, models)
    runtime.start()
    try:
        psvc = runtime.services["projects"]
        proj_a = psvc.add_project_message({"root": str(root_a), "name": "Outer"})["project"]
        proj_b = psvc.add_project_message({"root": str(root_b), "name": "Inner"})["project"]
        psvc.save_grant(proj_a["project_id"], {"tool": "run_command", "prefixes": ["echo"]})

        # Implicitly matched logged session under nested root B.
        sid_logged = runtime.admit(Message(
            uuid4().hex, "implicit-logged", source="cli", workspace=str(root_b),
        ))["session"]
        assert runtime.wait(timeout=5)
        assert psvc.project_id_for(sid_logged) == proj_b["project_id"]

        # Implicitly matched unlogged idle session under nested root B.
        sid_unlogged = runtime.start_session({
            "title": "implicit-unlogged", "source": "cli", "workspace": str(root_b),
        })
        assert psvc.project_id_for(sid_unlogged) == proj_b["project_id"]

        # Simulate crash right after store.finish_remove_project before clear_and_touch runs.
        real_finish = project_store.finish_remove_project
        removed_on_disk = []

        def crash_after_remove(path, pid):
            res = real_finish(path, pid)
            removed_on_disk.append(pid)
            raise RuntimeError("simulated crash after finish_remove_project")

        monkeypatch.setattr(project_store, "finish_remove_project", crash_after_remove)
        with pytest.raises(RuntimeError, match="simulated crash"):
            psvc.remove_project_message({"project_id": proj_b["project_id"]})
        monkeypatch.setattr(project_store, "finish_remove_project", real_finish)
        assert removed_on_disk == [proj_b["project_id"]]

        # Even after the simulated crash, neither session fell back to Outer (Project A)!
        assert psvc.project_id_for(sid_logged) is None
        assert psvc.project_id_for(sid_unlogged) is None
        assert runtime.services["permissions"].grants(sid_logged) == []
        assert runtime.services["permissions"].grants(sid_unlogged) == []
        assert any(
            rec.entry.type == SESSION_PROJECT_SET_TYPE and rec.entry.get("project_id") is None
            for rec in runtime.read_records(sid_logged)
        )
    finally:
        runtime.stop()
        runtime.store.close()

    # Delete state.sqlite completely and rebuild from logs -> logged session stays Unassigned!
    for suffix in ("", "-wal", "-shm"):
        Path(f"{paths.db}{suffix}").unlink(missing_ok=True)
    rebuilt = _runtime_with_real_workspaces(paths, models)
    rebuilt.start()
    try:
        assert rebuilt.services["projects"].project_id_for(sid_logged) is None
        assert rebuilt.services["permissions"].grants(sid_logged) == []
    finally:
        rebuilt.stop()
        rebuilt.store.close()


def test_save_grant_for_session_refuses_on_concurrent_reassignment(paths, tmp_path):
    """save_grant_for_session re-validates session binding inside the file lock and refuses
    writing a grant under the old project once the session moves."""
    root_a = tmp_path / "grant-a"
    root_b = tmp_path / "grant-b"
    root_a.mkdir()
    root_b.mkdir()
    models = {"race-grant": ScriptedModel([{"content": "ok"}])}
    runtime = _runtime_with_real_workspaces(paths, models)
    runtime.start()
    try:
        psvc = runtime.services["projects"]
        proj_a = psvc.add_project_message({"root": str(root_a), "name": "A"})["project"]
        proj_b = psvc.add_project_message({"root": str(root_b), "name": "B"})["project"]
        sid = runtime.admit(Message(
            uuid4().hex, "race-grant", source="cli", workspace=str(root_a),
        ))["session"]
        assert runtime.wait(timeout=5)
        assert psvc.project_id_for(sid) == proj_a["project_id"]

        # Move session to B, then attempt save_grant_for_session targeting A.
        psvc.set_session_project(sid, proj_b["project_id"])
        assert psvc.save_grant_for_session(
            sid, proj_a["project_id"], {"tool": "run_command", "prefixes": ["echo"]},
        ) is None
        assert psvc.project_grants(proj_a["project_id"]) == []

        # Also test direct store check hook refusing when binding flips inside paths.changing.
        assert project_store.save_project_grant(
            paths.projects,
            proj_b["project_id"],
            {"tool": "run_command", "prefixes": ["echo"]},
            session=sid,
            check=lambda _live: False,
        ) is None
        assert psvc.project_grants(proj_b["project_id"]) == []

        # Saving while bound to B succeeds.
        gid = psvc.save_grant_for_session(
            sid, proj_b["project_id"], {"tool": "run_command", "prefixes": ["echo"]},
        )
        assert gid is not None
        assert len(psvc.project_grants(proj_b["project_id"])) == 1
    finally:
        runtime.stop()
        runtime.store.close()


def test_forged_git_file_cannot_spoof_linked_worktree_match(paths, tmp_path):
    """An unregistered folder with a forged .git file pointing at a trusted repo's .git
    must resolve to Unassigned (None) and receive no Project grants, while a genuine
    registered linked worktree still resolves to the Project."""
    repo = tmp_path / "trusted-repo"
    _init_git_repo(repo)
    genuine_wt = tmp_path / "genuine-wt"
    subprocess.run(
        ["git", "-C", str(repo), "worktree", "add", "-q", "-b", "wt-branch", str(genuine_wt)],
        check=True,
    )

    forged_dir = tmp_path / "forged-wt"
    forged_dir.mkdir()
    (forged_dir / ".git").write_text(f"gitdir: {repo / '.git'}\n", encoding="utf-8")

    forged_wt_ptr = tmp_path / "forged-wt-ptr"
    forged_wt_ptr.mkdir()
    wt_admin = next((repo / ".git" / "worktrees").iterdir())
    (forged_wt_ptr / ".git").write_text(f"gitdir: {wt_admin}\n", encoding="utf-8")

    proj = project_store.add_project(paths.projects, str(repo), name="Trusted")
    project_store.save_project_grant(
        paths.projects, proj.project_id, {"tool": "run_command", "prefixes": ["echo"]},
    )
    projects = project_store.read_projects(paths.projects)

    # Genuine registered linked worktree matches.
    assert project_store.resolve_project_for_path(str(genuine_wt), projects) == proj.project_id
    # Forged unregistered checkouts pointing at .git or .git/worktrees/* do NOT match!
    assert project_store.resolve_project_for_path(str(forged_dir), projects) is None
    assert project_store.resolve_project_for_path(str(forged_wt_ptr), projects) is None


@pytest.mark.parametrize("ranks", [[], {"a": 1}, {"a": "abc0"}, {"a": "5", "b": "5"}])
def test_invalid_shortcut_order_allows_browsing_but_never_overwrites_the_file(paths, ranks):
    document = json.dumps({"file_format": 1, "projects": {}, "pin_order": ranks})
    paths.projects.parent.mkdir(parents=True, exist_ok=True)
    paths.projects.write_text(document, encoding="utf-8")
    notes = []
    assert project_store.read_sidebar(paths.projects, notes=notes)[2] == {}
    assert any("invalid shortcut order" in note for note in notes)
    with pytest.raises(ValueError, match="invalid 'pin_order' map"):
        project_store.order_pin(paths.projects, "a", "1", {"a"})
    assert paths.projects.read_text(encoding="utf-8") == document


def test_corrupt_projects_json_refuses_mutations_without_overwrite_and_enforces_0600(
    paths, tmp_path,
):
    """Corrupt or structurally invalid projects.json causes mutators to refuse without
    overwriting the file; valid mutations tighten an existing 0644 file to 0600."""
    root = tmp_path / "proj"
    root.mkdir()
    models = {"corrupt-test": ScriptedModel([{"content": "ok"}])}
    runtime = _runtime_with_real_workspaces(paths, models)
    runtime.start()
    try:
        psvc = runtime.services["projects"]

        # 1. Corrupt JSON refuses all mutations without clobbering the file.
        corrupt_text = "{not valid json\n"
        paths.projects.write_text(corrupt_text, encoding="utf-8")
        with pytest.raises(Refused):
            psvc.add_project_message({"root": str(root), "name": "X"})
        with pytest.raises(Refused):
            psvc.rename_project_message({"project_id": "proj_1", "name": "Y"})
        with pytest.raises(Refused):
            psvc.remove_project_message({"project_id": "proj_1"})
        with pytest.raises(Refused):
            psvc.save_grant("proj_1", {"tool": "run_command", "prefixes": ["echo"]})
        with pytest.raises(Refused):
            psvc.forget_grant("proj_1", "pg-1")
        assert paths.projects.read_text(encoding="utf-8") == corrupt_text

        # 2. Invalid top-level/map types also refuse without overwriting.
        bad_schema = json.dumps({"file_format": 1, "projects": [], "project_grants": {}})
        paths.projects.write_text(bad_schema, encoding="utf-8")
        with pytest.raises(ValueError, match="invalid 'projects' map"):
            project_store.add_project(paths.projects, str(root), name="X")
        assert paths.projects.read_text(encoding="utf-8") == bad_schema

        # 3. Pre-existing 0644 valid projects.json is tightened to 0600 on mutation.
        paths.projects.write_text(
            json.dumps({"file_format": 1, "projects": {}, "project_grants": {}}) + "\n",
            encoding="utf-8",
        )
        os.chmod(paths.projects, 0o644)
        assert stat.S_IMODE(paths.projects.stat().st_mode) == 0o644
        psvc.add_project_message({"root": str(root), "name": "Tightened"})
        assert stat.S_IMODE(paths.projects.stat().st_mode) == 0o600
    finally:
        runtime.stop()
        runtime.store.close()


def test_nested_project_removal_serializes_implicit_changes_and_resumes_mid_pinning(
    paths, tmp_path, monkeypatch,
):
    """Finding #4:
    (a) Concurrent start_session and set_session(workspace=...) serialize with
        remove_project_message via membership_guard, so no session enters B after
        the removal snapshot and flips to parent A.
    (b) Failing partway through pinning implicit sessions leaves a removing_projects
        tombstone so ALL sessions under B immediately resolve to Unassigned (not A),
        both live and across restart, and boot begin() finishes cleaning the tombstone.
    (c) Concurrent set_session(workspace=...) serializes with save_grant_for_session.
    """
    root_a = tmp_path / "outer"
    root_b = root_a / "inner"
    outside = tmp_path / "outside"
    root_b.mkdir(parents=True)
    outside.mkdir()
    models = {
        "b1": ScriptedModel([{"content": "ok"}]),
        "b2": ScriptedModel([{"content": "ok"}]),
        "mover": ScriptedModel([{"content": "ok"}]),
        "grant-mover": ScriptedModel([{"content": "ok"}]),
    }
    runtime = _runtime_with_real_workspaces(paths, models)
    runtime.start()
    release_pin = threading.Event()
    release_grant = threading.Event()
    try:
        psvc = runtime.services["projects"]
        proj_a = psvc.add_project_message({"root": str(root_a), "name": "Outer"})["project"]
        proj_b = psvc.add_project_message({"root": str(root_b), "name": "Inner"})["project"]
        psvc.save_grant(proj_a["project_id"], {"tool": "run_command", "prefixes": ["echo"]})
        psvc.save_grant(proj_b["project_id"], {"tool": "run_command", "prefixes": ["ls"]})

        sid_b1 = runtime.admit(Message(
            uuid4().hex, "b1", source="cli", workspace=str(root_b),
        ))["session"]
        sid_b2 = runtime.admit(Message(
            uuid4().hex, "b2", source="cli", workspace=str(root_b),
        ))["session"]
        sid_mover = runtime.start_session({
            "title": "mover", "source": "cli", "workspace": str(outside),
        })
        assert runtime.wait(timeout=5)
        assert psvc.project_id_for(sid_b1) == proj_b["project_id"]
        assert psvc.project_id_for(sid_b2) == proj_b["project_id"]

        # (a) Pause remove_project_message midway through pinning; verify start_session
        # and set_session(workspace=root_b) block on membership_guard and never observe B.
        in_pin = threading.Event()
        orig_persist = psvc._persist_session_project_locked
        pin_calls = []

        def pause_first_pin(sid, pid, **kwargs):
            pin_calls.append(sid)
            if len(pin_calls) == 1:
                in_pin.set()
                assert release_pin.wait(5.0)
            return orig_persist(sid, pid, **kwargs)

        monkeypatch.setattr(psvc, "_persist_session_project_locked", pause_first_pin)

        rem_box = {}

        def do_remove():
            rem_box["reply"] = psvc.remove_project_message({"project_id": proj_b["project_id"]})

        t_rem = threading.Thread(target=do_remove)
        t_rem.start()
        assert in_pin.wait(5.0)

        # Even mid-removal (while B is in removing_projects), sessions under B resolve to None,
        # NOT parent Project A, and B's grants are already gone.
        assert psvc.project_id_for(sid_b1) is None
        assert psvc.project_id_for(sid_b2) is None
        assert psvc.project_grants(proj_b["project_id"]) == []

        started_done = threading.Event()
        moved_done = threading.Event()
        started_box = {}

        def do_start():
            started_box["sid"] = runtime.start_session({
                "title": "raced-start", "source": "cli", "workspace": str(root_b),
            })
            started_done.set()

        def do_move():
            runtime.set_session(sid_mover, workspace=str(root_b))
            moved_done.set()

        t_start = threading.Thread(target=do_start)
        t_move = threading.Thread(target=do_move)
        t_start.start()
        t_move.start()
        # Both must remain serialized behind remove_project_message's membership lock.
        assert not started_done.wait(0.15)
        assert not moved_done.wait(0.15)

        release_pin.set()
        t_rem.join(5.0)
        t_start.join(5.0)
        t_move.join(5.0)
        assert not t_rem.is_alive() and not t_start.is_alive() and not t_move.is_alive()
        assert rem_box["reply"] == {"ok": True, "removed": proj_b["project_id"]}
        assert psvc.project_id_for(sid_b1) is None
        assert psvc.project_id_for(sid_b2) is None
        monkeypatch.setattr(psvc, "_persist_session_project_locked", orig_persist)

        # (b) Re-add nested Project B2 and crash midway through pinning two implicit sessions.
        root_b2 = root_a / "inner2"
        root_b2.mkdir()
        proj_b2 = psvc.add_project_message({"root": str(root_b2), "name": "Inner2"})["project"]
        psvc.save_grant(proj_b2["project_id"], {"tool": "run_command", "prefixes": ["pwd"]})
        sid_c1 = runtime.start_session({
            "title": "c1", "source": "cli", "workspace": str(root_b2),
        })
        sid_c2 = runtime.start_session({
            "title": "c2", "source": "cli", "workspace": str(root_b2),
        })
        assert psvc.project_id_for(sid_c1) == proj_b2["project_id"]
        assert psvc.project_id_for(sid_c2) == proj_b2["project_id"]

        fail_calls = []

        def fail_second_pin(sid, pid, **kwargs):
            fail_calls.append(sid)
            if len(fail_calls) == 2:
                raise RuntimeError("injected mid-pinning crash")
            return orig_persist(sid, pid, **kwargs)

        monkeypatch.setattr(psvc, "_persist_session_project_locked", fail_second_pin)
        with pytest.raises(RuntimeError, match="injected mid-pinning crash"):
            psvc.remove_project_message({"project_id": proj_b2["project_id"]})
        monkeypatch.setattr(psvc, "_persist_session_project_locked", orig_persist)

        # Tombstone is persisted in removing_projects; NEITHER c1 nor c2 falls back to parent A!
        assert proj_b2["project_id"] in project_store.read_removing_projects(paths.projects)
        assert psvc.project_id_for(sid_c1) is None
        assert psvc.project_id_for(sid_c2) is None
        assert psvc.project_grants(proj_b2["project_id"]) == []
        assert runtime.services["permissions"].grants(sid_c1) == []
        assert runtime.services["permissions"].grants(sid_c2) == []

        # (c) Serialize set_session(workspace=...) with save_grant_for_session.
        root_g = tmp_path / "grant-race"
        root_g.mkdir()
        proj_g = psvc.add_project_message({"root": str(root_g), "name": "GrantRace"})["project"]
        sid_g = runtime.start_session({
            "title": "grant-mover", "source": "cli", "workspace": str(root_g),
        })
        assert psvc.project_id_for(sid_g) == proj_g["project_id"]

        in_save_check = threading.Event()
        orig_save = project_store.save_project_grant

        def paused_save(path, pid, grant, *, session=None, check=None):
            if pid == proj_g["project_id"]:
                in_save_check.set()
                assert release_grant.wait(5.0)
            return orig_save(path, pid, grant, session=session, check=check)

        monkeypatch.setattr(project_store, "save_project_grant", paused_save)

        save_box = {}

        def do_save_grant():
            save_box["gid"] = psvc.save_grant_for_session(
                sid_g, proj_g["project_id"], {"tool": "run_command", "prefixes": ["echo"]},
            )

        t_save = threading.Thread(target=do_save_grant)
        t_save.start()
        assert in_save_check.wait(5.0)

        move_out_done = threading.Event()

        def do_move_out():
            runtime.set_session(sid_g, workspace=str(outside))
            move_out_done.set()

        t_move_out = threading.Thread(target=do_move_out)
        t_move_out.start()
        # Workspace update must block until save_grant_for_session finishes under _set_lock.
        assert not move_out_done.wait(0.15)
        release_grant.set()
        t_save.join(5.0)
        t_move_out.join(5.0)
        monkeypatch.setattr(project_store, "save_project_grant", orig_save)
        assert save_box["gid"] is not None
        assert psvc.project_id_for(sid_g) is None
        # Once moved out, a subsequent save_grant_for_session targeting proj_g is refused.
        assert psvc.save_grant_for_session(
            sid_g, proj_g["project_id"], {"tool": "run_command", "prefixes": ["ls"]},
        ) is None
    finally:
        release_pin.set()
        release_grant.set()
        runtime.stop()
        runtime.store.close()

    # Restarting runtime runs ProjectsService.begin(), which resumes and clears the tombstone.
    restarted = _runtime_with_real_workspaces(paths, models)
    restarted.start()
    try:
        psvc2 = restarted.services["projects"]
        assert project_store.read_removing_projects(paths.projects) == {}
        assert psvc2.project_id_for(sid_c1) is None
        assert psvc2.project_id_for(sid_c2) is None
    finally:
        restarted.stop()
        restarted.store.close()


def test_linked_worktree_with_trailing_space_resolves_to_project(tmp_path):
    """Finding #14: genuine linked Git worktrees whose folder names contain trailing
    spaces preserve literal path bytes and resolve to their Project."""
    pfile = tmp_path / "projects.json"
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    worktree = tmp_path / "wt-trailing "
    subprocess.run(
        ["git", "-C", str(repo), "worktree", "add", "-q", "-b", "wt-space", str(worktree)],
        check=True,
    )
    proj = project_store.add_project(pfile, str(repo), name="SpaceRepo")
    projects = project_store.read_projects(pfile)
    assert project_store.resolve_project_for_path(str(worktree), projects) == proj.project_id
    assert project_store.resolve_project_for_path(
        str(worktree / "frontend"), projects,
    ) == proj.project_id


def test_malformed_per_project_grant_collection_refuses_without_overwrite(paths, tmp_path):
    """Finding #15: a non-list per-Project grant collection causes strict mutators
    (save_project_grant, forget_project_grant, project/add) to fail without altering disk."""
    root = tmp_path / "proj"
    root2 = tmp_path / "proj2"
    root.mkdir()
    root2.mkdir()
    proj = project_store.add_project(paths.projects, str(root), name="Alpha")
    raw = json.loads(paths.projects.read_text(encoding="utf-8"))
    raw["project_grants"][proj.project_id] = {"corrupt": 1}
    seeded_bytes = (json.dumps(raw, indent=2) + "\n").encode("utf-8")
    paths.projects.write_bytes(seeded_bytes)

    with pytest.raises(ValueError, match="project_grants"):
        project_store.save_project_grant(
            paths.projects, proj.project_id, {"tool": "run_command", "prefixes": ["echo"]},
        )
    assert paths.projects.read_bytes() == seeded_bytes

    with pytest.raises(ValueError, match="project_grants"):
        project_store.forget_project_grant(paths.projects, proj.project_id, "pg-1")
    assert paths.projects.read_bytes() == seeded_bytes

    with pytest.raises(ValueError, match="project_grants"):
        project_store.add_project(paths.projects, str(root2), name="Beta")
    assert paths.projects.read_bytes() == seeded_bytes

    models = {"m": ScriptedModel([{"content": "ok"}])}
    runtime = _runtime_with_real_workspaces(paths, models)
    runtime.start()
    try:
        psvc = runtime.services["projects"]
        with pytest.raises(Refused, match="project_grants"):
            psvc.add_project_message({"root": str(root2), "name": "Beta"})
        with pytest.raises(Refused, match="project_grants"):
            psvc.save_grant(proj.project_id, {"tool": "run_command", "prefixes": ["echo"]})
        assert paths.projects.read_bytes() == seeded_bytes
    finally:
        runtime.stop()
        runtime.store.close()


def test_projects_boot_survives_leftover_removing_tombstone_with_blocked_session_log(
    paths, tmp_path,
):
    """ProjectsService.begin() must not abort server startup when a leftover
    removing tombstone has a session whose log is damaged/blocked; the tombstone
    stays intact so sessions resolve to Unassigned instead of a parent Project."""
    root_a = tmp_path / "outer_boot"
    root_b = root_a / "inner_boot"
    root_b.mkdir(parents=True)
    models = {"m": ScriptedModel([{"content": "ok"}])}
    runtime = _runtime_with_real_workspaces(paths, models)
    runtime.start()
    try:
        psvc = runtime.services["projects"]
        proj_a = psvc.add_project_message({"root": str(root_a), "name": "Outer"})["project"]
        proj_b = psvc.add_project_message({"root": str(root_b), "name": "Inner"})["project"]
        sid = runtime.admit(Message(
            uuid4().hex, "m", source="cli", workspace=str(root_b),
        ))["session"]
        assert runtime.wait(timeout=5)
        assert psvc.project_id_for(sid) == proj_b["project_id"]

        # Place proj_b into removing_projects, append a torn/corrupt tail after the
        # valid header, and reset log_seq so rebuild_ahead() marks sid blocked at boot.
        project_store.begin_remove_project(paths.projects, proj_b["project_id"])
        with (paths.sessions / f"{sid}.jsonl").open("a", encoding="utf-8") as stream:
            stream.write("not-valid-json\n")
        runtime.store.write(
            lambda db: db.execute("UPDATE sessions SET log_seq = 0 WHERE id = ?", (sid,))
        )
    finally:
        runtime.stop()
        runtime.store.close()

    restarted = _runtime_with_real_workspaces(paths, models)
    restarted.start()
    try:
        psvc2 = restarted.services["projects"]
        assert proj_b["project_id"] in project_store.read_removing_projects(paths.projects)
        # Session stays Unassigned rather than silently falling back to Outer (proj_a).
        assert psvc2.project_id_for(sid) is None
        assert restarted.services["permissions"].grants(sid) == []
    finally:
        restarted.stop()
        restarted.store.close()


def test_projects_boot_survives_blocked_newer_log_and_unreadable_log_tombstones(
    paths, tmp_path,
):
    """ProjectsService.begin() and _persist_session_project_locked must honor
    state.blocked, never misclassify NewerLog/OldLog as unlogged idle sessions,
    and never crash boot on unreadable (OSError) session logs."""
    from components.projects.service import SessionProjectGrants
    from core import timeline

    root_a = tmp_path / "outer_blocked"
    root_b = root_a / "inner_blocked"
    root_b.mkdir(parents=True)
    models = {"m": ScriptedModel([{"content": "ok"}, {"content": "ok"}, {"content": "ok"}])}
    runtime = _runtime_with_real_workspaces(paths, models)
    runtime.start()
    try:
        psvc = runtime.services["projects"]
        proj_a = psvc.add_project_message({"root": str(root_a), "name": "Outer"})["project"]
        proj_b = psvc.add_project_message({"root": str(root_b), "name": "Inner"})["project"]
        sid_newer = runtime.admit(Message(
            uuid4().hex, "m", source="cli", workspace=str(root_b),
        ))["session"]
        sid_unreadable = runtime.admit(Message(
            uuid4().hex, "m", source="cli", workspace=str(root_b),
        ))["session"]
        sid_live_newer = runtime.admit(Message(
            uuid4().hex, "m", source="cli", workspace=str(root_a),
        ))["session"]
        assert runtime.wait(timeout=5)
        assert psvc.project_id_for(sid_newer) == proj_b["project_id"]
        assert psvc.project_id_for(sid_unreadable) == proj_b["project_id"]
        assert psvc.project_id_for(sid_live_newer) == proj_a["project_id"]

        project_store.begin_remove_project(paths.projects, proj_b["project_id"])
        newer_log = paths.sessions / f"{sid_newer}.jsonl"
        lines = newer_log.read_text(encoding="utf-8").splitlines()
        header = json.loads(lines[0])
        header["format"] = timeline.LOG_FORMAT + 1
        lines[0] = json.dumps(header)
        newer_log.write_text("\n".join(lines) + "\n", encoding="utf-8")

        unreadable_log = paths.sessions / f"{sid_unreadable}.jsonl"
        unreadable_log.chmod(0o000)
        runtime.store.write(
            lambda db: db.execute(
                "UPDATE sessions SET log_seq = 0 WHERE id IN (?, ?)",
                (sid_newer, sid_unreadable),
            )
        )
    finally:
        runtime.stop()
        runtime.store.close()

    restarted = _runtime_with_real_workspaces(paths, models)
    try:
        restarted.start()
        psvc2 = restarted.services["projects"]
        assert restarted.state(sid_newer).blocked is True
        assert restarted.state(sid_unreadable).blocked is True
        assert proj_b["project_id"] in project_store.read_removing_projects(paths.projects)
        assert psvc2.project_id_for(sid_newer) is None
        assert psvc2.project_id_for(sid_unreadable) is None
        assert SessionProjectGrants(psvc2, sid_newer).grants() == []
        assert SessionProjectGrants(psvc2, sid_unreadable).grants() == []
        with pytest.raises(Refused, match="blocked"):
            psvc2.set_session_project_message({
                "session": sid_newer,
                "project_id": proj_a["project_id"],
            })
        with pytest.raises(Refused, match="blocked"):
            psvc2.set_session_project_message({
                "session": sid_unreadable,
                "project_id": proj_a["project_id"],
            })

        # Even when state.blocked starts False, a live NewerLog mutation must refuse
        # and mark the session blocked instead of taking the idle-unlogged SQLite path.
        assert restarted.state(sid_live_newer).blocked is False
        live_log = paths.sessions / f"{sid_live_newer}.jsonl"
        live_lines = live_log.read_text(encoding="utf-8").splitlines()
        live_header = json.loads(live_lines[0])
        live_header["format"] = timeline.LOG_FORMAT + 1
        live_lines[0] = json.dumps(live_header)
        live_log.write_text("\n".join(live_lines) + "\n", encoding="utf-8")
        with pytest.raises(Refused):
            psvc2.set_session_project_message({
                "session": sid_live_newer,
                "project_id": None,
            })
        assert restarted.state(sid_live_newer).blocked is True
        assert psvc2.project_id_for(sid_live_newer) == proj_a["project_id"]
    finally:
        unreadable_log.chmod(0o644)
        restarted.stop()
        restarted.store.close()


def test_transient_projects_json_failure_preserves_explicit_bindings_across_restart_and_rebuild(
    paths, tmp_path,
):
    """Corrupt or unreadable projects.json across begin() or rebuild() must never
    clear explicit session_projects bindings; restoring projects.json restores them."""
    root_a = tmp_path / "proj_transient"
    other_dir = tmp_path / "other_workspace"
    root_a.mkdir()
    other_dir.mkdir()
    models = {"m": ScriptedModel([{"content": "ok"}])}

    runtime = _runtime_with_real_workspaces(paths, models)
    runtime.start()
    try:
        psvc = runtime.services["projects"]
        proj_a = psvc.add_project_message({"root": str(root_a), "name": "TransientA"})["project"]
        pid_a = proj_a["project_id"]

        # Create one logged session and one idle unlogged session, both explicitly bound to proj_a.
        sid_logged = runtime.admit(Message(
            uuid4().hex, "m", source="cli", workspace=str(other_dir),
        ))["session"]
        assert runtime.wait(timeout=5)
        psvc.set_session_project_message({"session": sid_logged, "project_id": pid_a})

        sid_unlogged = runtime.start_session({
            "title": "unlogged-explicit", "source": "cli", "workspace": str(other_dir),
        })
        psvc.set_session_project_message({"session": sid_unlogged, "project_id": pid_a})

        assert psvc.project_id_for(sid_logged) == pid_a
        assert psvc.project_id_for(sid_unlogged) == pid_a
    finally:
        runtime.stop()
        runtime.store.close()

    valid_bytes = paths.projects.read_bytes()

    # Strict read checks: missing file returns {}, corrupt/invalid raises ValueError.
    assert project_store.read_projects(tmp_path / "missing-projects.json", strict=True) == {}

    # 1. Corrupt JSON across restart (begin()) preserves both logged and unlogged SQLite bindings.
    paths.projects.write_text("{corrupt json\n", encoding="utf-8")
    with pytest.raises(ValueError, match="could not be read"):
        project_store.read_projects(paths.projects, strict=True)

    corrupt_rt = _runtime_with_real_workspaces(paths, models)
    corrupt_rt.start()
    try:
        psvc_c = corrupt_rt.services["projects"]
        assert psvc_c.project_id_for(sid_logged) is None
        assert psvc_c.project_id_for(sid_unlogged) is None
        rows = {
            row["session"]: row["project_id"]
            for row in corrupt_rt.store.query("SELECT session, project_id FROM session_projects")
        }
        assert rows[sid_logged] == pid_a
        assert rows[sid_unlogged] == pid_a
        # Turn-1 header snapshotting also preserves the recorded binding during transient corruption.
        assert psvc_c.header_row_fields(sid_unlogged) == {
            "project_binding": {"project_id": pid_a, "explicit": True},
        }
        # Restoring valid projects.json immediately restores resolution for both sessions.
        paths.projects.write_bytes(valid_bytes)
        assert psvc_c.project_id_for(sid_logged) == pid_a
        assert psvc_c.project_id_for(sid_unlogged) == pid_a
    finally:
        corrupt_rt.stop()
        corrupt_rt.store.close()

    # 2. Malformed project entry inside projects.json fails strict read instead of dropping it.
    bad_entry = json.loads(valid_bytes.decode("utf-8"))
    bad_entry["projects"][pid_a] = {"project_id": pid_a, "name": ""}
    paths.projects.write_text(json.dumps(bad_entry) + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="invalid 'projects' entry"):
        project_store.read_projects(paths.projects, strict=True)

    # 3. Unreadable projects.json across full SQLite rebuild() + begin() preserves logged binding.
    paths.projects.write_bytes(valid_bytes)
    paths.projects.chmod(0o000)
    rebuilt_rt = None
    try:
        for suffix in ("", "-wal", "-shm"):
            Path(f"{paths.db}{suffix}").unlink(missing_ok=True)
        rebuilt_rt = _runtime_with_real_workspaces(paths, models)
        rebuilt_rt.start()
        psvc_r = rebuilt_rt.services["projects"]
        assert psvc_r.project_id_for(sid_logged) is None
        rebuilt_rows = {
            row["session"]: row["project_id"]
            for row in rebuilt_rt.store.query("SELECT session, project_id FROM session_projects")
        }
        assert rebuilt_rows[sid_logged] == pid_a

        paths.projects.chmod(0o600)
        assert psvc_r.project_id_for(sid_logged) == pid_a
    finally:
        paths.projects.chmod(0o600)
        if rebuilt_rt is not None:
            rebuilt_rt.stop()
            rebuilt_rt.store.close()


def test_linked_worktree_preserves_embedded_newline_and_non_utf8_bytes(tmp_path, monkeypatch):
    """Linked-worktree discovery preserves embedded newlines and legal non-UTF-8 Unix path bytes."""
    pfile = tmp_path / "projects.json"
    repo = tmp_path / "repo-bytes"
    _init_git_repo(repo)
    proj = project_store.add_project(pfile, str(repo), name="ByteRepo")
    projects = project_store.read_projects(pfile)

    # 1. Real linked worktree with an embedded newline in its directory name.
    wt_newline = tmp_path / "wt\nline"
    subprocess.run(
        ["git", "-C", str(repo), "worktree", "add", "-q", "-b", "wt-nl", str(wt_newline)],
        check=True,
    )
    info_nl = project_store._git_worktree_info(wt_newline)
    assert info_nl is not None
    assert info_nl[1] == Path(os.path.realpath(wt_newline))
    assert info_nl[1] in project_store._git_registered_worktrees(repo)
    assert project_store.resolve_project_for_path(str(wt_newline), projects) == proj.project_id
    assert project_store.resolve_project_for_path(
        str(wt_newline / "frontend"), projects,
    ) == proj.project_id

    # 2. Real linked worktree with legal non-UTF-8 bytes on POSIX filesystems.
    wt_non_utf8_bytes = os.fsencode(tmp_path) + b"/wt-\xff-bin"
    wt_non_utf8 = os.fsdecode(wt_non_utf8_bytes)
    subprocess.run(
        [
            b"git", b"-C", os.fsencode(repo),
            b"worktree", b"add", b"-q", b"-b", b"wt-bin", wt_non_utf8_bytes,
        ],
        check=True,
    )
    info_bin = project_store._git_worktree_info(wt_non_utf8)
    assert info_bin is not None
    assert info_bin[1] == Path(os.path.realpath(wt_non_utf8))
    assert info_bin[1] in project_store._git_registered_worktrees(repo)
    assert project_store.resolve_project_for_path(wt_non_utf8, projects) == proj.project_id
    assert project_store.resolve_project_for_path(
        os.path.join(wt_non_utf8, "frontend"), projects,
    ) == proj.project_id

    # 3. Direct unit check of raw bytes decoding for _git_worktree_info & _git_registered_worktrees.
    fake_common = b"/fake/repo/.git"
    fake_top = b"/fake/wt\nline-\xff "
    fake_probe = tmp_path / "fake-probe"
    fake_probe.mkdir()

    def fake_run(cmd, *, capture_output, text, timeout):
        assert capture_output is True
        assert text is False
        if "rev-parse" in cmd:
            if "--git-common-dir" in cmd:
                return subprocess.CompletedProcess(cmd, 0, stdout=fake_common + b"\n", stderr=b"")
            if "--show-toplevel" in cmd:
                return subprocess.CompletedProcess(cmd, 0, stdout=fake_top + b"\n", stderr=b"")
        if "worktree" in cmd:
            payload = (
                b"worktree /fake/repo\x00HEAD abc\x00\x00"
                b"worktree " + fake_top + b"\x00HEAD def\x00\x00"
            )
            return subprocess.CompletedProcess(cmd, 0, stdout=payload, stderr=b"")
        raise AssertionError(f"unexpected git call: {cmd!r}")

    monkeypatch.setattr(project_store.subprocess, "run", fake_run)
    monkeypatch.setattr(project_store.os.path, "realpath", lambda value: os.fsdecode(value))
    unit_info = project_store._git_worktree_info(fake_probe)
    assert unit_info == (Path(os.fsdecode(fake_common)), Path(os.fsdecode(fake_top)))
    unit_registered = project_store._git_registered_worktrees(fake_probe)
    assert Path(os.fsdecode(fake_top)) in unit_registered


def test_sidebar_position_survives_rebuild_and_waiting_without_reordering_peers(paths, tmp_path):
    from client.session_list import pinned_sessions

    first = tmp_path / "work"
    second = tmp_path / "art"
    first.mkdir()
    second.mkdir()
    models = {name: ScriptedModel([{"content": "done"}]) for name in ("one", "two", "three", "other", "loose")}
    rt = _runtime_with_real_workspaces(paths, models)
    rt.start()

    def order(runtime, ids):
        return [row["id"] for row in runtime.sessions() if row["id"] in ids]

    def pin(sid, value):
        assert service.pin_message({"session": sid, "pinned": value}) == {"ok": True}

    def shortcuts(runtime):
        return [row["id"] for row in pinned_sessions(runtime.sessions())]

    def move(sid, anchor, position="before", section="tree"):
        assert service.reorder_session_message({
            "session": sid, "anchor": anchor, "position": position, "section": section,
        }) == {"ok": True}

    def start(name, folder=first):
        return rt.start_session({"title": name, "source": "cli", "workspace": str(folder)})

    def turn(sid):
        rt.admit(Message(uuid4().hex, "hello", session=sid, source="cli"))
        assert rt.wait(timeout=5)

    try:
        service = rt.services["projects"]
        a, b = [service.add_project_message({"root": str(folder)})["project"]["project_id"]
                for folder in (first, second)]
        service.reorder_project_message({"project_id": b, "anchor": a, "position": "before"})
        service.rename_project_message({"project_id": a, "name": "Workspace"})
        assert [p.project_id for p in project_store.list_projects(paths.projects)] == [b, a]

        one, two = start("one"), start("two")
        pin(one, True)
        pin(one, True)
        assert [record.entry.type for record in rt.read_records(one)] == [
            "sessions/header", "projects/session_position",
        ]
        assert not models["one"].calls
        turn(one)
        turn(two)
        pin(two, True)
        assert order(rt, [one, two]) == [two, one]
        assert shortcuts(rt) == [two, one]
        before = rt.read_records(two)[-1].seq
        move(one, two)
        assert rt.read_records(two)[-1].seq == before
        assert order(rt, [one, two]) == [one, two]
        assert shortcuts(rt) == [two, one]
        move(one, two, section="pinned")
        assert shortcuts(rt) == [one, two]
        pin(two, False)
        three = start("three")
        turn(three)
        group = [three, one, two]
        assert order(rt, group) == group
        with pytest.raises(Refused, match="two pinned"):
            move(one, two, section="pinned")
        with pytest.raises(Refused, match="section"):
            move(one, two, section="unknown")
        move(three, one, "after")
        assert order(rt, group) == [one, three, two]
        move(three, two, "after")
        rt.store.update_session(three, state="waiting", updated_at=time.time() + 60)
        assert order(rt, group) == [one, two, three]
        rt.store.update_session(three, state="idle")
        other, loose = start("other", second), start("loose", tmp_path)
        for peer in (other, loose):
            turn(peer)
            with pytest.raises(Refused, match="same project"):
                move(two, peer)
        assert rows_check.differences(paths, lambda saved: _runtime_with_real_workspaces(saved, models)) == []
        # Fork logs contain the parent's copied position events. None are the child's.
        children = [rt.fork(one)["session"]["id"] for _ in range(2)]
        assert not any(rt.store.session(sid)["pinned"] for sid in children)
        move(*children)
        cousin = rt.fork(two)["session"]["id"]
        with pytest.raises(Refused, match="parent"):
            move(children[0], cousin)
        with pytest.raises(Refused, match="parent"):
            move(children[0], two)
        service.set_session_project(other, None)
        move(other, loose)
        assert order(rt, [other, loose]) == [other, loose]
        pin(three, True)
        move(three, one)
        assert order(rt, group) == [three, one, two]
        pin(children[0], True)
        pin(loose, True)
        move(children[0], one, section="pinned")
        move(three, one, "after", section="pinned")
        expected_pins = [loose, children[0], one, three]
        assert shortcuts(rt) == expected_pins
        assert order(rt, children) == children and order(rt, group) == group
        with pytest.raises(Refused, match="parent"):
            move(children[0], one)
        with pytest.raises(Refused, match="same project"):
            move(loose, one)

        def positions(runtime):
            return {r["id"]: (r["pinned"], r["sort_order"], r.get("pin_order")) for r in runtime.sessions()}

        before = positions(rt)
        assert len(before) == len(set(value[1] for value in before.values()))
        # New forks leave the copied prefix unprojected until their first turn or boot.
        # Compare each position before the boot projection, then all rows afterwards.
        rt.rebuild_ahead()
        assert positions(rt) == before
        assert rows_check.differences(paths, lambda saved: _runtime_with_real_workspaces(saved, models)) == []
    finally:
        rt.stop()
        rt.store.close()

    for suffix in ("", "-wal", "-shm"):
        Path(f"{paths.db}{suffix}").unlink(missing_ok=True)
    rebuilt = _runtime_with_real_workspaces(paths, models)
    rebuilt.start()
    try:
        assert [p.project_id for p in project_store.list_projects(paths.projects)] == [b, a]
        assert positions(rebuilt) == before
        assert shortcuts(rebuilt) == expected_pins
        assert order(rebuilt, group) == [three, one, two]
        assert order(rebuilt, children) == children
        assert order(rebuilt, [other, loose]) == [other, loose]
        service = rebuilt.services["projects"]
        pin(children[0], False)
        assert shortcuts(rebuilt) == [loose, one, three]
        assert order(rebuilt, children) == children
    finally:
        rebuilt.stop()
        rebuilt.store.close()


def test_private_fractional_positions_stay_distinct_after_repeated_tight_drops():
    from components.projects.service import _rank_near
    from server.replies import session_order

    rows = {sid: dict(id=sid, created_at=123, sort_order=None) for sid in ("a", "b", "c", "d")}
    for i in range(400):
        here = "bd"[i % 2]
        rows[here]["sort_order"] = _rank_near(rows, here, "c", "before" if i % 4 < 2 else "after")
        keys = [session_order(row) for row in rows.values()]
        assert len(set(keys)) == len(keys)
        assert (session_order(rows[here]) > session_order(rows["c"])) == (i % 4 < 2)
        assert max(keys) < session_order(dict(id="new", created_at=123.000001, sort_order=None))
