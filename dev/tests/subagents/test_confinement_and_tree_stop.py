"""Unlimited confined subagents, monotonic intersection, durable ceilings,
multi-path writable_paths sandboxing, and serialized atomic tree stop."""

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

import assembly
from components.files import tool as file_tools
from components.sandbox.sandbox import Sandbox, SandboxError
from components.shell import tool as shell_tools
from components.subagents import confinement as confine
from core import entries, timeline
from core.asking import PARK
from dev.evalkit.scripted import ScriptedModel
from helpers import attach_ask_when, bash, entry_records
from server.main import build_runtime
from server.services import Refused
from settings import DEFAULTS
from sessions.log import Log
from test_park import FakeConsent
from test_runtime import run_until_idle, send
from test_subagents import bind_commissioner, answer, children, start, tree_runtime


def _wait_for(predicate, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


def _matching_host_pids(marker):
    """Return host PIDs whose /proc/<pid>/cmdline contains `marker`."""
    found = []
    needle = marker.encode()
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        pid = int(entry)
        if pid == os.getpid():
            continue
        try:
            cmdline = Path(f"/proc/{pid}/cmdline").read_bytes()
        except OSError:
            continue
        if needle in cmdline:
            found.append(pid)
    return found


def _start_with(title, context="fresh", task="Do work.", **extra):
    return {"tools": [("start_subagent", {
        "task": task,
        "context": context,
        "title": title,
        **extra,
    })]}


def test_unlimited_depth_three_mixes_fork_handoff_and_pending_switch(tree_runtime):
    """Default max_subagent_depth=0 allows 3+ nested levels mixing fork, handoff,
    and pending session switches."""
    models = {
        "root": ScriptedModel([
            answer("Root warmed up."),
            _start_with("lvl1", context={"fork_from": "COMMISSIONER"}, task="Spawn level 2."),
            answer("Root waiting on lvl1."),
            answer("Root done."),
        ]),
        "lvl1": ScriptedModel([
            _start_with("lvl2", context="fresh", task="Spawn level 3."),
            answer("lvl1 done."),
        ]),
        "lvl2": ScriptedModel([
            answer("lvl2 warm."),
            _start_with("lvl3", context={"fork_from": "COMMISSIONER"}, task="Finish leaf."),
            answer("lvl2 done."),
        ]),
        "lvl3": ScriptedModel([
            answer("leaf-ok"),
        ]),
    }
    runtime = tree_runtime(models)
    try:
        root = send(runtime, "root")["session"]
        run_until_idle(runtime)
        # Queue a pending switch on root before Turn 2 spawns lvl1 via fork.
        runtime.set_session(root, network="off")
        send(runtime, "go", session=root)
        run_until_idle(runtime)

        c1, = children(runtime, root)
        c2, = children(runtime, c1)
        # Warm lvl2 so lvl3 forks from a finished turn at depth 3.
        send(runtime, "spawn-leaf", session=c2)
        run_until_idle(runtime)
        c3, = children(runtime, c2)

        subagents = runtime.services["subagents"]
        assert subagents.depth(root) == 0
        assert subagents.depth(c1) == 1
        assert subagents.depth(c2) == 2
        assert subagents.depth(c3) == 3
        assert len(subagents.below(root)) == 3
        # Pending network="off" switch on root took effect and propagated monotonically.
        for sid in (root, c1, c2, c3):
            assert runtime.store.session(sid)["network"] == "off"
        assert runtime.read_branch(c3)[-1].entry.get("answer") == "leaf-ok"
    finally:
        runtime.stop()
        runtime.store.close()


def test_subagents_false_omits_tool_and_refuses_direct_start(tree_runtime):
    """Setting subagents=False hides start_subagent from schemas and refuses calls."""
    models = {
        "root": ScriptedModel([
            answer("Turn 1 with subagents disabled."),
        ]),
    }
    runtime = tree_runtime(models)
    try:
        root = send(runtime, "root")["session"]
        runtime.set_session(root, subagents=False)
        run_until_idle(runtime)

        # Turn 1 applied the switch: start_subagent was omitted from the live session's schemas.
        session = runtime.harness(root)
        schema_names = {s["function"]["name"] for s in session.tool_schemas()}
        assert "start_subagent" not in schema_names

        child_id, problem = session.tool_context["session_subagents"].start(
            "Should be refused.", "fresh", "blocked",
        )
        assert child_id is None
        assert problem is not None and "disabled" in problem.lower()
        assert children(runtime, root) == []
    finally:
        runtime.stop()
        runtime.store.close()


def test_subagent_model_and_effort_inheritance_vs_default(tree_runtime):
    """subagent_model and subagent_effort override parent defaults, while explicit
    args override both and unset inherits from parent."""
    models = {
        "root": ScriptedModel([
            _start_with("inherited", task="Use configured subagent defaults."),
            _start_with(
                "explicit",
                task="Use explicit child model and default effort.",
                model="ollama/child",
                effort="default",
            ),
            answer("Both spawned."),
        ]),
        "inherited": ScriptedModel([answer("ok-inherited")]),
        "explicit": ScriptedModel([answer("ok-explicit")]),
    }
    runtime = tree_runtime(
        models,
        config={
            "subagent_model": "cfg/sub-route",
            "subagent_effort": "low",
        },
    )
    try:
        root = send(runtime, "root")["session"]
        run_until_idle(runtime)
        by_title = {
            runtime.store.session(cid)["title"]: cid
            for cid in children(runtime, root)
        }
        inherited_id = by_title["inherited"]
        explicit_id = by_title["explicit"]

        assert runtime.store.session(inherited_id)["model"] == "cfg/sub-route"
        assert runtime.runs_with(inherited_id)["thinking_effort"] == "low"

        assert runtime.store.session(explicit_id)["model"] == "ollama/child"
        assert runtime.runs_with(explicit_id)["thinking_effort"] == "default"
    finally:
        runtime.stop()
        runtime.store.close()


def test_monotonic_confinement_intersection_units(tmp_path):
    """confinement.py strictly narrows across mode, network, writable_paths,
    budget_weighted_tokens, and timeout_seconds."""
    assert confine.intersect_mode("readOnly", "full") == "readOnly"
    assert confine.intersect_mode("workspace", "full") == "workspace"
    assert confine.intersect_mode("full", "workspace") == "workspace"
    assert confine.intersect_mode("workspace", None) == "workspace"
    with pytest.raises(ValueError):
        confine.intersect_mode("ask", None)

    assert confine.intersect_network("off", "on") == "off"
    assert confine.intersect_network("on", "on") == "on"
    assert confine.intersect_network("on", "off") == "off"
    assert confine.intersect_network("on", None) == "on"

    dir_a = tmp_path / "a"
    dir_a_sub = dir_a / "sub"
    dir_b = tmp_path / "b"
    dir_c = tmp_path / "c"
    for folder in (dir_a, dir_a_sub, dir_b, dir_c):
        folder.mkdir(parents=True)
    link = tmp_path / "link_a"
    link.symlink_to(dir_a)

    assert confine.intersect_writable_paths(
        (str(dir_a), str(dir_b)), [str(dir_a_sub), str(dir_c)], parent_mode="full",
    ) == (str(dir_a_sub),)
    assert confine.intersect_writable_paths(
        (str(dir_a),), [str(dir_c)], parent_mode="full",
    ) == ()
    assert confine.intersect_writable_paths(
        None, [str(dir_a)], parent_mode="readOnly",
    ) == ()
    with pytest.raises(ValueError, match="without symlinks"):
        confine.normalize_writable_paths([str(link)])
    with pytest.raises(ValueError, match="filesystem root"):
        confine.normalize_writable_paths(["/"])
    with pytest.raises(ValueError, match="absolute"):
        confine.normalize_writable_paths(["relative/dir"])

    assert confine.intersect_budget_weighted_tokens(1000, 2000) == 1000
    assert confine.intersect_budget_weighted_tokens(1000, 400) == 400
    assert confine.intersect_budget_weighted_tokens(0, 400) == 0
    assert confine.intersect_timeout_seconds(10.0, 25.0) == 10.0
    assert confine.intersect_timeout_seconds(10.0, 3.5) == 3.5
    assert confine.intersect_timeout_seconds(0.0, 3.5) == 0.0


def test_durable_ceiling_blocks_session_set_escalation_and_survives_rebuild(
    tree_runtime, paths, tmp_path,
):
    """Spawned subagent persists a durable ceiling in SQLite and header row['pins']
    that blocks session/set escalation even after deleting and rebuilding state.sqlite."""
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    sub_dir = tmp_path / "workspace" / "sub"
    sub_dir.mkdir(parents=True)
    models = {
        "root": ScriptedModel([
            _start_with(
                "confined-child",
                task="Work read-only.",
                mode="readOnly",
                network="off",
                writable_paths=[str(sub_dir)],
                budget_weighted_tokens=50_000,
                turn_timeout_seconds=30,
            ),
            answer("Root done."),
        ]),
        "confined-child": ScriptedModel([
            _start_with(
                "grandchild",
                task="Try to escalate.",
                mode="full",
                network="on",
                writable_paths=[str(outside_dir)],
                budget_weighted_tokens=500_000,
                turn_timeout_seconds=300,
            ),
            answer("Child done."),
        ]),
        "grandchild": ScriptedModel([answer("Grandchild done.")]),
    }
    runtime = tree_runtime(models)
    try:
        root = send(
            runtime, "root", mode="full", network="on",
            workspace=str(tmp_path / "workspace"),
        )["session"]
        run_until_idle(runtime)
        child, = children(runtime, root)
        grandchild, = children(runtime, child)

        # Neither child nor grandchild escalated beyond readOnly / off.
        assert runtime.store.session(child)["mode"] == "readOnly"
        assert runtime.store.session(child)["network"] == "off"
        assert runtime.store.session(grandchild)["mode"] == "readOnly"
        assert runtime.store.session(grandchild)["network"] == "off"

        # session/set refuses widening mode, network, or workspace past ceiling.
        with pytest.raises(Refused, match="ceiling"):
            runtime.set_session(child, mode="workspace")
        with pytest.raises(Refused, match="ceiling"):
            runtime.set_session(child, network="on")
        with pytest.raises(Refused, match="ceiling"):
            runtime.set_session(child, workspace=str(outside_dir))

        # Durable header carries pins/ceiling so deleting state.sqlite and rebuilding preserves it.
        header = Log(paths.sessions / f"{child}.jsonl").first_record()
        header_pins = header.entry.get("row", {}).get("pins")
        assert header_pins is not None
        assert header_pins["ceiling"]["mode"] == "readOnly"
        assert header_pins["ceiling"]["network"] == "off"
    finally:
        runtime.stop()
        runtime.store.close()

    # Delete state.sqlite completely and reopen a fresh runtime to rebuild from logs.
    for suffix in ("", "-wal", "-shm"):
        paths.db.with_name(paths.db.name + suffix).unlink(missing_ok=True)
    rebuilt = tree_runtime(models)
    try:
        rebuilt.start()
        rebuilt_row = rebuilt.store.session(child)
        assert rebuilt_row is not None
        assert json.loads(rebuilt_row["pins"])["ceiling"]["mode"] == "readOnly"
        with pytest.raises(Refused, match="ceiling"):
            rebuilt.set_session(child, mode="full")
        with pytest.raises(Refused, match="ceiling"):
            rebuilt.set_session(child, network="on")
    finally:
        rebuilt.stop()
        rebuilt.store.close()


def test_sandbox_multi_path_writable_paths_across_bash_write_edit_full_and_confinement(
    paths, tmp_path, visible_dir,
):
    """Multi-path writable_paths enforces exact write boundaries across bash, write,
    edit, mode='full', and confinement='workspace-only', and rejects symlinks/protected paths."""
    workspace = visible_dir / "ws"
    dir_a = visible_dir / "dir_a"
    dir_b = visible_dir / "dir_b"
    dir_c = visible_dir / "dir_c"
    for folder in (workspace, dir_a, dir_b, dir_c):
        folder.mkdir()
    (dir_a / ".git").mkdir()
    (dir_a / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
    (dir_a / "ZERO.md").write_text("protected instructions\n")
    symlink_dir = visible_dir / "sym_dir"
    symlink_dir.symlink_to(dir_a)

    # Reject symlinks, non-directories, custody, and '/' in Sandbox directly.
    for bad in (
        [str(symlink_dir)],
        [str(dir_a / "ZERO.md")],
        [str(paths.custody)],
        ["/"],
    ):
        with pytest.raises(ValueError):
            Sandbox(workspace, writable_paths=bad, allow_network=False)

    # mode='full' with narrowed writable_paths MUST instantiate Sandbox (never Unsandboxed).
    full_session = assembly.make_session(
        "scripted",
        tmp_path / "trajectories",
        client=ScriptedModel([]),
        mode="full",
        network="off",
        workspace=workspace,
        writable_paths=[str(dir_a), str(dir_b)],
        on_a_server=True,
    )
    box = full_session.tool_context["sandbox"]
    assert isinstance(box, Sandbox)
    assert box.sandboxed is True
    assert full_session.tool_context["outside"] is None
    assert full_session.tool_context["writable_paths_narrowed"] is True

    # Real bwrap confines writes by directory, regardless of the leaf name.
    ok_res = shell_tools.run_command(
        f"echo a > {dir_a}/from_bash.txt && echo b > {dir_b}/from_bash.txt && echo ok",
        sandbox=box,
        limits=assembly.DEFAULT_LIMITS,
    )
    assert "ok" in ok_res.text
    assert (dir_a / "from_bash.txt").read_text().strip() == "a"
    assert (dir_b / "from_bash.txt").read_text().strip() == "b"

    for blocked_target in (
        dir_c / "blocked.txt",
        workspace / "blocked.txt",
    ):
        res = shell_tools.run_command(
            f"echo nope > {blocked_target}",
            sandbox=box,
            limits=assembly.DEFAULT_LIMITS,
        )
        assert "Exit code" in res.text
    assert not (dir_c / "blocked.txt").exists()
    assert not (workspace / "blocked.txt").exists()
    for path in (dir_a / ".git" / "config", dir_a / "ZERO.md"):
        result = shell_tools.run_command(
            f"echo project > {path}", sandbox=box, limits=assembly.DEFAULT_LIMITS,
        )
        assert "Exit code: 0" in result.text and path.read_text() == "project\n"
        assert file_tools.edit_file(str(path), "project", "updated", sandbox=box).startswith("Edited")
        assert path.read_text() == "updated\n"
        assert "Replaced" in file_tools.write_file(str(path), "reset", sandbox=box)
        assert path.read_text() == "reset"

    # write and edit tools enforce the same multi-path boundary.
    w_ok = file_tools.write_file(str(dir_b / "note.txt"), "hello world\n", sandbox=box)
    assert w_ok.startswith("Created ")
    e_ok = file_tools.edit_file(
        str(dir_b / "note.txt"), "hello", "goodbye", sandbox=box,
    )
    assert "Replaced" in e_ok or "Edited" in e_ok or "Updated" in e_ok
    assert (dir_b / "note.txt").read_text() == "goodbye world\n"

    w_denied = file_tools.write_file(str(dir_c / "denied.txt"), "no", sandbox=box)
    assert not (dir_c / "denied.txt").exists()
    assert "Not changed" in w_denied or "Read-only" in w_denied or "read-only" in w_denied.lower()

    # without_changes() clears writable_paths cleanly.
    ro_box = box.without_changes()
    assert ro_box.writable_paths == ()
    assert ro_box.read_only is True

    # confinement='workspace-only' clips writable_paths to workspace and forwards them to write_sandbox.
    ws_sub = workspace / "ws_sub"
    ws_sub.mkdir()
    ws_only = assembly.make_session(
        "scripted",
        tmp_path / "trajectories2",
        client=ScriptedModel([]),
        mode="workspace",
        network="off",
        workspace=workspace,
        confinement="workspace-only",
        writable_paths=[str(ws_sub), str(dir_a)],
    )
    write_box = ws_only.tool_context["write_sandbox"]
    assert isinstance(write_box, Sandbox)
    assert write_box.writable_paths == (ws_sub,)
    assert file_tools.write_file(
        str(ws_sub / "ws_only.txt"), "ok", sandbox=ws_only.tool_context["sandbox"],
        write_sandbox=write_box,
    ).startswith("Created ")
    file_tools.write_file(
        str(dir_a / "ws_only_blocked.txt"), "no",
        sandbox=ws_only.tool_context["sandbox"],
        write_sandbox=write_box,
    )
    assert not (dir_a / "ws_only_blocked.txt").exists()
    file_tools.write_file(
        str(workspace / "ws_top_blocked.txt"), "no",
        sandbox=ws_only.tool_context["sandbox"],
        write_sandbox=write_box,
    )
    assert not (workspace / "ws_top_blocked.txt").exists()


def test_workspace_only_confinement_narrows_to_read_only_for_readonly_child(
    paths, tmp_path, visible_dir,
):
    """A child narrowing mode='readOnly' under a confinement='workspace-only' parent
    must also narrow confinement to 'read-only'."""
    ws = visible_dir / "confined_ws"
    ws.mkdir()
    models = {
        "parent": ScriptedModel([answer("Parent ready.")]),
        "ro-child": ScriptedModel([answer("Child done.")]),
    }

    def session(sid, info, log=None, ask=PARK):
        return assembly.server_session(
            paths, sid, info, log=log, ask=ask, client=models[info["title"]],
            instructions=None, workspace=ws, workspace_writes=True,
            limits={"model_retry_seconds": 0},
        )

    runtime = build_runtime(
        paths, session, model="scripted", make_consent=lambda _: FakeConsent(),
    )
    try:
        parent = send(
            runtime, "parent", mode="workspace", network="off", workspace=str(ws),
        )["session"]
        runtime.store.update_session(parent, confinement="workspace-only")
        run_until_idle(runtime)
        child, problem = runtime.services["subagents"].start(
            parent,
            runtime.harness(parent),
            "Stay read-only.",
            "fresh",
            "ro-child",
            1,
            mode="readOnly",
        )
        assert problem is None and child is not None
        run_until_idle(runtime)
        child_row = runtime.store.session(child)
        assert child_row["mode"] == "readOnly"
        assert child_row["confinement"] == "read-only"
        with pytest.raises(Refused, match="ceiling|read-only"):
            runtime.set_session(
                child,
                confinement="workspace-only",
                mode="workspace",
                model="scripted",
                thinking_effort="default",
                workspace=str(ws),
            )
    finally:
        runtime.stop()
        runtime.store.close()


def test_atomic_tree_stop_reaps_three_levels_suppresses_notices_and_preserves_unrelated_exit(
    paths, tmp_path, visible_dir,
):
    """Ancestor stop reaps 3-level foreground and background processes with 0 leaked PIDs,
    suppresses stopping-subtree job/terminal notices, preserves unrelated session exit codes,
    and reports settled=False honestly on settlement timeout."""
    ws = visible_dir / "tree_ws"
    ws.mkdir()
    fg_ready = ws / "l3_fg.ready"
    bg_ready = ws / "l2_bg.ready"
    marker_fg = f"zero-w2-fg-{os.getpid()}-{time.monotonic_ns()}"
    marker_bg = f"zero-w2-bg-{os.getpid()}-{time.monotonic_ns()}"

    fg_cmd = (
        f"touch {fg_ready}; "
        f"exec python3 -c 'import sys, time; time.sleep(60)' {marker_fg}"
    )
    bg_cmd = (
        f"touch {bg_ready}; "
        f"exec python3 -c 'import sys, time; time.sleep(60)' {marker_bg}"
    )

    models = {
        "root": ScriptedModel([
            _start_with("lvl1", task="Start lvl2."),
            bash("sleep 60"),
        ]),
        "lvl1": ScriptedModel([
            _start_with("lvl2", task="Start bg job and lvl3."),
            bash("sleep 60"),
        ]),
        "lvl2": ScriptedModel([
            {"tools": [
                ("run_command", {"command": bg_cmd, "background": True}),
                ("start_subagent", {
                    "task": "Run foreground sleep.",
                    "context": "fresh",
                    "title": "lvl3",
                }),
            ]},
            bash("sleep 60"),
        ]),
        "lvl3": ScriptedModel([
            bash(fg_cmd),
        ]),
        "unrelated": ScriptedModel([
            {"tools": [("run_command", {"command": "sleep 0.4; exit 42", "background": True})]},
            answer("Started unrelated job."),
            answer("Saw exit 42."),
        ]),
    }

    def session(sid, info, log=None, ask=PARK):
        return assembly.server_session(
            paths, sid, info, log=log, ask=ask, client=models[info["title"]],
            instructions=None, workspace=ws, workspace_writes=True,
            limits={"model_retry_seconds": 0, "command_foreground_seconds": 60},
        )

    runtime = build_runtime(
        paths, session, model="scripted", make_consent=lambda _: FakeConsent(),
        tick=0.05,
    )
    runtime.start()
    try:
        unrelated = send(runtime, "unrelated", mode="workspace", workspace=str(ws))["session"]
        root = send(runtime, "root", mode="workspace", workspace=str(ws))["session"]
        assert _wait_for(
            lambda: fg_ready.exists() and bg_ready.exists()
            and bool(_matching_host_pids(marker_fg))
            and bool(_matching_host_pids(marker_bg)),
            timeout=15.0,
        )

        descendants = runtime.descendant_sessions(root)
        assert len(descendants) == 3

        # Stop root: must stop and reap all 3 levels (foreground + background).
        result = runtime.stop_turn(root, "stop-tree-1", "cli", settle_timeout_seconds=10.0)
        assert result["stopped"] is True
        assert result["settled"] is True
        assert set(result["stopped_descendants"]) == set(descendants)

        # Verify 0 leaked host PIDs after settled tree stop.
        assert _matching_host_pids(marker_fg) == []
        assert _matching_host_pids(marker_bg) == []

        # Verify silent ancestor_stop: no job:end notice queued to lvl2, and no terminal
        # subagent notice queued to root from the stopped subtree.
        lvl2 = next(sid for sid in descendants if runtime.store.session(sid)["title"] == "lvl2")
        lvl2_rows = runtime.store.rows(lvl2)
        assert not any(row["id"].startswith("job:") for row in lvl2_rows)
        root_rows = runtime.store.rows(root)
        assert not any(row["id"].startswith("subagent:") for row in root_rows)

        # Unrelated session's background job must preserve its exact exit code 42!
        assert _wait_for(
            lambda: any(
                job["session"] == unrelated and job["state"] == "ended"
                for job in runtime.services["jobs"].store.jobs()
            ),
            timeout=10.0,
        )
        unrelated_job = next(
            job for job in runtime.services["jobs"].store.jobs()
            if job["session"] == unrelated
        )
        assert unrelated_job["exit_code"] == 42
        assert runtime.wait(timeout=10.0)
    finally:
        runtime.stop()
        runtime.store.close()


def test_tree_stop_serialization_and_unsettled_timeout_reporting(paths, tmp_path):
    """tree_stop_count blocks concurrent child spawn, job start, and notice wakes;
    a runner that does not finish before settle_timeout_seconds reports settled=False."""
    ws = tmp_path / "serial_ws"
    ws.mkdir()
    entered = threading.Event()
    release = threading.Event()

    class BlockingModel(ScriptedModel):
        def create(self, *args, **kwargs):
            entered.set()
            release.wait(10)
            return super().create(*args, **kwargs)

    from core.hooks import Hook

    class HoldRunnerOnTurnEnd(Hook):
        def turn_end(self, turn):
            release.wait(10)

    models = {
        "root": BlockingModel([answer("Late answer.")]),
        "child": ScriptedModel([answer("Child answer.")]),
    }

    def session(sid, info, log=None, ask=PARK):
        built = assembly.server_session(
            paths, sid, info, log=log, ask=ask, client=models[info["title"]],
            instructions=None, workspace=ws, workspace_writes=True,
            limits={"model_retry_seconds": 0},
        )
        if info["title"] == "root":
            built.hooks.hooks.append(HoldRunnerOnTurnEnd())
        return built

    runtime = build_runtime(
        paths, session, model="scripted", make_consent=lambda _: FakeConsent(),
    )
    runtime.start()
    try:
        root = send(runtime, "root", mode="workspace")["session"]
        assert entered.wait(5)

        # While tree_stop_count > 0, child spawn and job start must abort cleanly.
        runtime.mark_tree_stopping([root])
        try:
            child_id, problem = runtime.services["subagents"].start(
                root, runtime.live[root], "Late child", "fresh", "child", 1,
            )
            assert child_id is None
            assert "stopping" in problem.lower()
            proc = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(10)"],
                start_new_session=True, stdout=subprocess.PIPE,
            )
            with pytest.raises(Refused, match="stopping"):
                runtime.services["jobs"].start(root, proc, "sleep 10")
            assert proc.poll() is not None and proc.stdout.closed
        finally:
            runtime.unmark_tree_stopping([root])

        # Calling stop_turn with a short settle_timeout_seconds while model is blocked
        # must report settled=False honestly.
        res = runtime.stop_turn(root, "stop-timeout", "cli", settle_timeout_seconds=0.05)
        assert res["stopped"] is True
        assert res["settled"] is False
    finally:
        release.set()
        runtime.wait(timeout=5)
        runtime.stop()
        runtime.store.close()


def test_writer_terminal_notice_and_tree_stop_lock_never_deadlock(paths, tmp_path):
    """Holding tree_stop_gate (exclusive or shared) across store.write() while the SQLite
    Writer thread runs terminal_notice deliver(db) -> is_stopping_tree(parent, db=db) must never deadlock."""
    ws = tmp_path / "deadlock_ws"
    ws.mkdir()
    models = {
        "root": ScriptedModel([answer("Root ready.")]),
        "child": ScriptedModel([answer("Child done.")]),
    }

    def session(sid, info, log=None, ask=PARK):
        return assembly.server_session(
            paths, sid, info, log=log, ask=ask, client=models[info["title"]],
            instructions=None, workspace=ws, workspace_writes=True,
            limits={"model_retry_seconds": 0},
        )

    runtime = build_runtime(
        paths, session, model="scripted", make_consent=lambda _: FakeConsent(),
    )
    try:
        root = send(runtime, "root", mode="workspace", workspace=str(ws))["session"]
        run_until_idle(runtime)
        child, problem = runtime.services["subagents"].start(
            root, runtime.harness(root), "Work.", "fresh", "child", 1,
        )
        assert problem is None and child is not None
        run_until_idle(runtime)

        for gate_mode, gate_ctx in (
            ("exclusive", runtime.tree_stop_gate.exclusive),
            ("shared", runtime.tree_stop_gate.shared),
        ):
            writer_entered = threading.Event()
            holder_acquired = threading.Event()
            results = {}

            def writer_callback_thread():
                def cb(db):
                    writer_entered.set()
                    assert holder_acquired.wait(5.0)
                    results["stopping"] = runtime.is_stopping_tree(child, db=db)

                runtime.store.write(cb)

            def tree_gate_holder_thread():
                assert writer_entered.wait(5.0)
                with gate_ctx():
                    holder_acquired.set()
                    # Mirrors JobsService.start / SubagentsService.create / _stop_tree:
                    # calls store.write() while holding tree_stop_gate.
                    results["write_ok"] = runtime.store.write(
                        lambda db: db.execute("SELECT 1").fetchone()[0],
                    )

            t_writer = threading.Thread(target=writer_callback_thread, daemon=True)
            t_holder = threading.Thread(target=tree_gate_holder_thread, daemon=True)
            t_writer.start()
            t_holder.start()
            t_writer.join(5.0)
            t_holder.join(5.0)
            assert not t_writer.is_alive(), f"Writer thread deadlocked with tree_stop_gate.{gate_mode}!"
            assert not t_holder.is_alive(), f"tree_stop_gate.{gate_mode} holder deadlocked with Writer!"
            assert results == {"stopping": False, "write_ok": 1}
    finally:
        runtime.stop()
        runtime.store.close()


def test_tree_stop_gate_allows_concurrent_shared_and_blocks_exclusive():
    """TreeStopGate allows concurrent shared holders, blocks exclusive until all shared
    exit, and blocks new shared callers while exclusive is waiting or active."""
    from server.runtime import TreeStopGate

    gate = TreeStopGate()
    shared_rendezvous = threading.Barrier(2, timeout=5.0)
    both_shared_entered = threading.Event()
    release_shared_one = threading.Event()
    release_shared_two = threading.Event()
    exclusive_entered = threading.Event()
    release_exclusive = threading.Event()
    shared_while_waiting_entered = threading.Event()
    shared_while_active_entered = threading.Event()

    def shared_holder(release_event):
        with gate.shared():
            if shared_rendezvous.wait() == 0:
                both_shared_entered.set()
            assert release_event.wait(5.0)

    def exclusive_holder():
        with gate.exclusive():
            exclusive_entered.set()
            assert release_exclusive.wait(5.0)

    def late_shared_holder(entered_event):
        with gate.shared():
            entered_event.set()

    t_shared_one = threading.Thread(target=shared_holder, args=(release_shared_one,), daemon=True)
    t_shared_two = threading.Thread(target=shared_holder, args=(release_shared_two,), daemon=True)
    t_shared_one.start()
    t_shared_two.start()
    # Both shared threads must pass the rendezvous barrier concurrently inside gate.shared().
    assert both_shared_entered.wait(5.0)

    t_exclusive = threading.Thread(target=exclusive_holder, daemon=True)
    t_exclusive.start()
    # Wait until the exclusive caller is registered as waiting on the gate.
    assert _wait_for(lambda: gate._waiting_exclusive_count == 1, timeout=5.0)
    assert not exclusive_entered.wait(0.05)

    # Writer-preferring: a new shared caller blocks while an exclusive caller is waiting.
    t_shared_waiting = threading.Thread(
        target=late_shared_holder, args=(shared_while_waiting_entered,), daemon=True,
    )
    t_shared_waiting.start()
    assert not shared_while_waiting_entered.wait(0.05)

    # Releasing only one shared holder must not let exclusive or the late shared caller proceed.
    release_shared_one.set()
    t_shared_one.join(5.0)
    assert not t_shared_one.is_alive()
    assert not exclusive_entered.wait(0.05)
    assert not shared_while_waiting_entered.is_set()

    # Releasing the second shared holder lets exclusive enter while late shared stays blocked.
    release_shared_two.set()
    t_shared_two.join(5.0)
    assert not t_shared_two.is_alive()
    assert exclusive_entered.wait(5.0)
    assert not shared_while_waiting_entered.wait(0.05)

    # A shared caller arriving while exclusive is active must also block until exclusive exits.
    t_shared_active = threading.Thread(
        target=late_shared_holder, args=(shared_while_active_entered,), daemon=True,
    )
    t_shared_active.start()
    assert not shared_while_active_entered.wait(0.05)

    # Releasing exclusive unblocks both waiting shared callers.
    release_exclusive.set()
    t_exclusive.join(5.0)
    t_shared_waiting.join(5.0)
    t_shared_active.join(5.0)
    assert not t_exclusive.is_alive()
    assert not t_shared_waiting.is_alive()
    assert not t_shared_active.is_alive()
    assert shared_while_waiting_entered.is_set()
    assert shared_while_active_entered.is_set()


def test_initial_pins_validation_and_workspace_bounding_on_start_submit_and_subagent(
    paths, tmp_path, visible_dir,
):
    """Invalid or workspace-widening initial_pins are refused on session/start,
    session/submit, and start_subagent, including non-directories and private custody."""
    from protocol import version
    from server.server import Server

    ws = visible_dir / "pin_ws"
    sub = ws / "sub"
    outside = visible_dir / "pin_outside"
    git_dir = ws / ".git"
    for folder in (ws, sub, outside, git_dir):
        folder.mkdir(parents=True)
    zero_md = ws / "ZERO.md"
    zero_md.write_text("protected\n")
    sym = ws / "sym_sub"
    sym.symlink_to(sub)
    paths.custody.mkdir(parents=True, exist_ok=True)

    models = {"root": ScriptedModel([answer("Root ready.")])}

    def session(sid, info, log=None, ask=PARK):
        return assembly.server_session(
            paths, sid, info, log=log, ask=ask, client=models["root"],
            instructions=None, workspace=ws, workspace_writes=True,
            limits={"model_retry_seconds": 0},
        )

    runtime = build_runtime(
        paths, session, model="scripted", make_consent=lambda _: FakeConsent(),
    )
    server = Server(runtime, paths)
    try:
        # 1. Invalid budget_weighted_tokens, timeout_seconds, and writable_paths refused
        # on BOTH session/start AND session/submit.
        bad_pin_cases = [
            {"budget_weighted_tokens": -1},
            {"budget_weighted_tokens": 0},
            {"budget_weighted_tokens": True},
            {"timeout_seconds": 0},
            {"timeout_seconds": -2.0},
            {"timeout_seconds": True},
            {"timeout_seconds": float("nan")},
            {"timeout_seconds": float("inf")},
            {"writable_paths": "not-a-list"},
            {"writable_paths": ["relative/path"]},
            {"writable_paths": ["/"]},
            {"writable_paths": [str(sym)]},
            {"writable_paths": [str(zero_md)]},
            {"writable_paths": [str(paths.custody)]},
            # Workspace-widening in workspace mode must be refused!
            {"mode": "workspace", "writable_paths": [str(outside)]},
            {"mode": "readOnly", "writable_paths": [str(sub)]},
        ]
        for idx, extra in enumerate(bad_pin_cases):
            start_reply = server.answered({
                "message": "session/start",
                "title": f"bad-start-{idx}",
                "source": "cli",
                "workspace": str(ws),
                **extra,
            }, version.PROTOCOL)
            assert start_reply["ok"] is False, (extra, start_reply)

            submit_reply = server.answered({
                "message": "session/submit",
                "id": f"bad-sub-{idx}",
                "text": "hello",
                "source": "cli",
                "workspace": str(ws),
                **extra,
            }, version.PROTOCOL)
            assert submit_reply["ok"] is False, (extra, submit_reply)

        # Workspace-only confined session also refuses outside writable_paths.
        confined_bad = server.answered({
            "message": "session/start",
            "title": "bad-confined",
            "source": "cli",
            "mode": "workspace",
            "confinement": "workspace-only",
            "model": "scripted",
            "thinking_effort": "default",
            "network": "off",
            "workspace": str(ws),
            "writable_paths": [str(outside)],
        }, version.PROTOCOL)
        assert confined_bad["ok"] is False, confined_bad

        # Valid inside-workspace writable_paths succeeds in workspace mode.
        ok_ws = server.answered({
            "message": "session/start",
            "title": "ok-ws",
            "source": "cli",
            "mode": "workspace",
            "workspace": str(ws),
            "writable_paths": [str(sub)],
            "budget_weighted_tokens": 10_000,
            "timeout_seconds": 15.0,
        }, version.PROTOCOL)
        assert ok_ws["ok"] is True

        # Valid outside writable_paths succeeds in full mode (and forces Sandbox).
        ok_full = server.answered({
            "message": "session/start",
            "title": "ok-full",
            "source": "cli",
            "mode": "full",
            "workspace": str(ws),
            "writable_paths": [str(outside)],
        }, version.PROTOCOL)
        assert ok_full["ok"] is True
        selected = server.answered({
            "message": "session/start", "title": "git only", "source": "cli",
            "mode": "workspace", "workspace": str(ws), "writable_paths": [str(git_dir)],
        }, version.PROTOCOL)
        assert selected["ok"], selected
        assert runtime.harness(selected["session"]).tool_context["sandbox"].writable_paths == (git_dir,)

        # A full child keeps the host view. A confined child cannot pin its instance.
        root = send(runtime, "root", mode="full", workspace=str(ws))["session"]
        run_until_idle(runtime)
        for bad_dir, mode in ((zero_md, "full"), (paths.custody, "workspace"), (sym, "full")):
            cid, problem = runtime.services["subagents"].start(
                root,
                runtime.harness(root),
                "Bad path",
                "fresh",
                "bad-child",
                1,
                mode=mode, writable_paths=[str(bad_dir)],
            )
            assert cid is None
            assert problem is not None and problem.startswith("Not started:")
        assert children(runtime, root) == []
        cid, problem = runtime.services["subagents"].start(
            root, runtime.harness(root), "Inspect the folder", "fresh", "child", 1,
            mode="full", writable_paths=[str(paths.custody)],
        )
        assert cid and problem is None
        child = runtime.harness(cid).tool_context["sandbox"]
        assert child.mount_plan().hidden == ()
        assert child.mount_plan().writable == (paths.custody,)
    finally:
        runtime.stop()
        runtime.store.close()


def test_per_session_subagents_true_and_subagent_model_none_override_global_config(
    tree_runtime, tmp_path,
):
    """With global subagents=False and subagent_model='global/sub', an explicit
    per-session subagents=True enables spawning and explicit subagent_model=None
    resets child model inheritance back to the session's own model."""
    from server.server import Server

    ws = tmp_path / "workspace"
    ws.mkdir(exist_ok=True)
    models = {
        "unpinned": ScriptedModel([answer("Unpinned ready.")]),
        "pinned-on": ScriptedModel([
            _start_with("child-a", task="Use session model."),
            answer("Spawned child-a."),
        ]),
        "switched-on": ScriptedModel([
            answer("Before switch."),
            _start_with("child-b", task="After switch."),
            answer("Spawned child-b."),
        ]),
        "child-a": ScriptedModel([answer("child-a ok")]),
        "child-b": ScriptedModel([answer("child-b ok")]),
    }
    runtime = tree_runtime(
        models,
        config={"subagents": False, "subagent_model": "global/sub"},
    )
    server = Server(runtime, runtime.paths)
    try:
        # 1. Unpinned session inherits global subagents=False.
        unpinned = send(runtime, "unpinned", workspace=str(ws))["session"]
        run_until_idle(runtime)
        unpinned_tools = {s["function"]["name"] for s in runtime.harness(unpinned).tool_schemas()}
        assert "start_subagent" not in unpinned_tools

        # 2. session/start(subagents=True, subagent_model=None) overrides BOTH globals!
        started = server.answer({
            "message": "session/start",
            "title": "pinned-on",
            "source": "cli",
            "workspace": str(ws),
            "subagents": True,
            "subagent_model": None,
        })
        assert started["ok"] is True
        pinned_sid = started["session"]
        send(runtime, "go", session=pinned_sid)
        run_until_idle(runtime)
        child_a, = children(runtime, pinned_sid)
        # Child used session model ("scripted"), NOT global "global/sub"!
        assert runtime.store.session(child_a)["model"] == "scripted"
        # Rebuilding harness preserves the explicit subagents=True pin over global False.
        runtime.live.clear()
        rebuilt_tools = {s["function"]["name"] for s in runtime.harness(pinned_sid).tool_schemas()}
        assert "start_subagent" in rebuilt_tools

        # 3. session/set(sid, subagents=True, subagent_model=None) also overrides globals!
        switched = send(runtime, "switched-on", workspace=str(ws))["session"]
        run_until_idle(runtime)
        assert "start_subagent" not in {
            s["function"]["name"] for s in runtime.harness(switched).tool_schemas()
        }
        runtime.set_session(switched, subagents=True, subagent_model=None)
        send(runtime, "spawn-now", session=switched)
        run_until_idle(runtime)
        child_b, = children(runtime, switched)
        assert runtime.store.session(child_b)["model"] == "scripted"
    finally:
        runtime.stop()
        runtime.store.close()


def test_tree_stop_prevents_turn_start_across_next_queued_to_running_window(
    paths, tmp_path, monkeypatch,
):
    """Pausing a descendant runner between next_queued() and run_turn() while
    stop_turn(root) runs must settle promptly with 0 model calls and a withdrawn row."""
    ws = tmp_path / "race_ws"
    ws.mkdir()
    child_model = ScriptedModel([{"silent": 5, "content": "Should never run."}])
    models = {
        "root": ScriptedModel([answer("Root ready.")]),
        "child": child_model,
    }

    def session(sid, info, log=None, ask=PARK):
        return assembly.server_session(
            paths, sid, info, log=log, ask=ask, client=models[info["title"]],
            instructions=None, workspace=ws, workspace_writes=True,
            limits={"model_retry_seconds": 0},
        )

    runtime = build_runtime(
        paths, session, model="scripted", make_consent=lambda _: FakeConsent(),
    )
    runtime.start()
    entered_window = threading.Event()
    release_window = threading.Event()
    raced_rows = []
    try:
        root = send(runtime, "root", mode="workspace", workspace=str(ws))["session"]
        assert runtime.wait(timeout=5.0)

        original_run_turn = runtime.run_turn

        def paused_run_turn(sid, row, lock=None):
            if sid != root and not raced_rows:
                raced_rows.append((sid, row["id"]))
                entered_window.set()
                assert release_window.wait(5.0)
            return original_run_turn(sid, row, lock=lock)

        monkeypatch.setattr(runtime, "run_turn", paused_run_turn)

        child, problem = runtime.services["subagents"].start(
            root, runtime.harness(root), "Do raced work.", "fresh", "child", 1,
        )
        assert problem is None and child is not None
        assert entered_window.wait(5.0)
        child_sid, raced_row_id = raced_rows[0]
        assert child_sid == child
        assert runtime.state(child_sid).runner is not None
        assert runtime.state(child_sid).running is None

        # Simulate the delivered state before stop_turn scans descendants so
        # _stop_descendants cannot rely on queued_dropped and run_turn must withdraw it.
        runtime.store.write(
            lambda db: db.execute(
                "UPDATE inbox SET status = 'delivered' WHERE id = ?",
                (raced_row_id,),
            )
        )

        stop_outcome = {}
        entered_wait = threading.Event()
        original_wait_settled = runtime.admission._wait_runners_settled

        def traced_wait_settled(sids, current_thread, deadline):
            entered_wait.set()
            return original_wait_settled(sids, current_thread, deadline)

        monkeypatch.setattr(
            runtime.admission, "_wait_runners_settled", traced_wait_settled,
        )

        def call_stop():
            started_at = time.monotonic()
            stop_outcome["reply"] = runtime.stop_turn(
                root, "stop-raced-tree", "cli", settle_timeout_seconds=5.0,
            )
            stop_outcome["elapsed_seconds"] = time.monotonic() - started_at

        stop_thread = threading.Thread(target=call_stop, daemon=True)
        stop_thread.start()
        # Wait until _stop_tree has scanned descendants and is waiting on child's runner.
        assert entered_wait.wait(5.0)
        assert runtime.is_stopping_tree(child_sid)
        assert runtime.is_stopping_descendant(child_sid)
        assert not runtime.is_stopping_descendant(root)
        assert stop_thread.is_alive()

        release_window.set()
        stop_thread.join(5.0)
        assert not stop_thread.is_alive()

        reply = stop_outcome["reply"]
        assert stop_outcome["elapsed_seconds"] < 2.0
        assert reply["stopped"] is True
        assert reply["settled"] is True
        assert child_sid in reply["stopped_descendants"]
        assert len(child_model.calls) == 0

        row, = runtime.store.query("SELECT * FROM inbox WHERE id = ?", raced_row_id)
        assert row["status"] == "done"
        assert json.loads(row["payload"]).get("withdrawn") == 1
    finally:
        release_window.set()
        runtime.wait(timeout=5.0)
        runtime.stop()
        runtime.store.close()


def test_stop_tree_expected_seq_mismatch_never_mutates_descendant_or_strands_concurrent_admit(
    paths, tmp_path, monkeypatch,
):
    """A stale expected_seq on stop_turn(root) must return seq_advanced without
    marking descendants stopping, withdrawing child turns, or stranding concurrent admits."""
    ws = tmp_path / "seq_mismatch_ws"
    ws.mkdir()
    child_model_entered = threading.Event()

    class TracingModel(ScriptedModel):
        def create(self, *args, **kwargs):
            child_model_entered.set()
            return super().create(*args, **kwargs)

    child_model = TracingModel([answer("Child finished cleanly.")])
    root_model = ScriptedModel([
        answer("Root ready."),
        answer("Concurrent turn done."),
        answer("Noticed child."),
    ])
    models = {
        "root": root_model,
        "child": child_model,
    }

    def session(sid, info, log=None, ask=PARK):
        return assembly.server_session(
            paths, sid, info, log=log, ask=ask, client=models[info["title"]],
            instructions=None, workspace=ws, workspace_writes=True,
            limits={"model_retry_seconds": 0},
        )

    runtime = build_runtime(
        paths, session, model="scripted", make_consent=lambda _: FakeConsent(),
    )
    runtime.start()
    child_entered_window = threading.Event()
    release_child_window = threading.Event()
    raced_child_rows = []
    admit_outcome = {}
    admit_thread = None
    try:
        root = send(runtime, "root", mode="workspace", workspace=str(ws))["session"]
        assert runtime.wait(timeout=5.0)

        original_run_turn = runtime.run_turn

        def paused_run_turn(sid, row, lock=None):
            if sid != root and not raced_child_rows:
                raced_child_rows.append((sid, row["id"]))
                child_entered_window.set()
                assert release_child_window.wait(5.0)
            return original_run_turn(sid, row, lock=lock)

        monkeypatch.setattr(runtime, "run_turn", paused_run_turn)

        child, problem = runtime.services["subagents"].start(
            root, runtime.harness(root), "Do child work.", "fresh", "child", 1,
        )
        assert problem is None and child is not None
        assert child_entered_window.wait(5.0)
        child_sid, child_row_id = raced_child_rows[0]
        assert child_sid == child

        original_check_expected_seq = runtime.check_expected_seq
        seq_checked = threading.Event()

        def call_concurrent_admit():
            admit_outcome["ack"] = send(
                runtime, "concurrent-admit", session=root, msg_id="msg-concurrent-admit",
            )

        def traced_check_expected_seq(sid, expected_seq):
            nonlocal admit_thread
            if sid == root and expected_seq == 0 and not seq_checked.is_set():
                seq_checked.set()
                # Tree must NOT be marked stopping before expected_seq passes.
                assert not runtime.is_stopping_tree(root)
                assert not runtime.is_stopping_tree(child_sid)
                assert not runtime.is_stopping_descendant(child_sid)
                admit_thread = threading.Thread(target=call_concurrent_admit, daemon=True)
                admit_thread.start()
                # Release child while stop_turn holds tree_stop_gate.exclusive() + root lock:
                # child must run its model call rather than withdrawing itself.
                release_child_window.set()
                assert child_model_entered.wait(5.0)
            return original_check_expected_seq(sid, expected_seq)

        monkeypatch.setattr(runtime, "check_expected_seq", traced_check_expected_seq)

        reply = runtime.stop_turn(root, "stop-stale-seq", "cli", expected_seq=0)
        assert seq_checked.is_set()
        assert reply["status"] == "seq_advanced"
        assert reply["current_seq"] > 0

        assert admit_thread is not None
        admit_thread.join(5.0)
        assert not admit_thread.is_alive()
        assert admit_outcome["ack"]["admitted"] is True

        assert runtime.wait(timeout=5.0)
        assert len(child_model.calls) == 1

        child_row, = runtime.store.query("SELECT * FROM inbox WHERE id = ?", child_row_id)
        assert child_row["status"] == "done"
        assert not json.loads(child_row["payload"]).get("withdrawn")

        admit_row, = runtime.store.query(
            "SELECT * FROM inbox WHERE id = ?", "msg-concurrent-admit",
        )
        assert admit_row["status"] == "done"
        assert not json.loads(admit_row["payload"]).get("withdrawn")

        stranded = runtime.store.query("SELECT * FROM inbox WHERE status = 'queued'")
        assert stranded == []
    finally:
        release_child_window.set()
        runtime.wait(timeout=5.0)
        runtime.stop()
        runtime.store.close()


def test_stop_turn_root_across_runner_start_never_strands_or_silently_withdraws_root(
    paths, tmp_path, monkeypatch,
):
    """send(root) + stop_turn(root) across runner-start and next_queued -> run_turn
    windows must never strand queued rows or silently withdraw root's turn."""
    ws = tmp_path / "root_race_ws"
    ws.mkdir()
    turn_calls_done = []
    turn_events = [threading.Event(), threading.Event(), threading.Event()]

    class SignallingModel(ScriptedModel):
        def create(self, *args, **kwargs):
            idx = len(turn_calls_done)
            turn_calls_done.append(idx)
            if idx < len(turn_events):
                turn_events[idx].set()
            return super().create(*args, **kwargs)

    root_model = SignallingModel([
        answer("Turn 1 ready."),
        answer("Turn A answered."),
        answer("Turn B answered."),
    ])

    def session(sid, info, log=None, ask=PARK):
        return assembly.server_session(
            paths, sid, info, log=log, ask=ask, client=root_model,
            instructions=None, workspace=ws, workspace_writes=True,
            limits={"model_retry_seconds": 0},
        )

    runtime = build_runtime(
        paths, session, model="scripted", make_consent=lambda _: FakeConsent(),
    )
    runtime.start()
    release_stop_phase1 = threading.Event()
    release_stop_phase2 = threading.Event()
    release_turn_b_window = threading.Event()
    try:
        root = send(runtime, "root", mode="workspace", workspace=str(ws))["session"]
        assert runtime.wait(timeout=5.0)
        assert len(root_model.calls) == 1

        # Phase 1: send(root) while stop_turn(root) holds root in _stopping_counts
        # (runner-start window) must start root's runner and never strand in 'queued'.
        original_stop_descendants = runtime.admission._stop_descendants
        stop_marked_phase1 = threading.Event()

        def paused_stop_descendants_phase1(sid, descendants, *, detail_prefix="ancestor stop"):
            stop_marked_phase1.set()
            assert release_stop_phase1.wait(5.0)
            return original_stop_descendants(sid, descendants, detail_prefix=detail_prefix)

        monkeypatch.setattr(
            runtime.admission, "_stop_descendants", paused_stop_descendants_phase1,
        )

        phase1_outcome = {}

        def call_stop_phase1():
            phase1_outcome["reply"] = runtime.stop_turn(
                root, "stop-root-phase1", "cli", settle_timeout_seconds=5.0,
            )

        t_stop_1 = threading.Thread(target=call_stop_phase1, daemon=True)
        t_stop_1.start()
        assert stop_marked_phase1.wait(5.0)
        assert runtime.is_stopping_tree(root)
        assert not runtime.is_stopping_descendant(root)

        send(runtime, "turn-a", session=root, msg_id="msg-root-turn-a")
        # Root's runner starts and executes Turn A even while root is in _stopping_counts.
        assert turn_events[1].wait(5.0)
        release_stop_phase1.set()
        t_stop_1.join(5.0)
        assert not t_stop_1.is_alive()

        reply_1 = phase1_outcome["reply"]
        assert reply_1["stopped"] is False
        assert reply_1["withdrawn"] == []
        assert reply_1["settled"] is True
        assert runtime.wait(timeout=5.0)

        # Phase 2: pause root between next_queued() and run_turn(), start stop_turn(root),
        # and resume root's run_turn while root is in _stopping_counts.
        original_run_turn = runtime.run_turn
        entered_turn_b_window = threading.Event()
        paused_turn_b = []

        def paused_root_run_turn(sid, row, lock=None):
            if sid == root and row["id"] == "msg-root-turn-b" and not paused_turn_b:
                paused_turn_b.append(row["id"])
                entered_turn_b_window.set()
                assert release_turn_b_window.wait(5.0)
            return original_run_turn(sid, row, lock=lock)

        monkeypatch.setattr(runtime, "run_turn", paused_root_run_turn)

        stop_marked_phase2 = threading.Event()

        def paused_stop_descendants_phase2(sid, descendants, *, detail_prefix="ancestor stop"):
            stop_marked_phase2.set()
            assert release_stop_phase2.wait(5.0)
            return original_stop_descendants(sid, descendants, detail_prefix=detail_prefix)

        monkeypatch.setattr(
            runtime.admission, "_stop_descendants", paused_stop_descendants_phase2,
        )

        send(runtime, "turn-b", session=root, msg_id="msg-root-turn-b")
        assert entered_turn_b_window.wait(5.0)
        assert runtime.state(root).runner is not None
        assert runtime.state(root).running is None

        phase2_outcome = {}

        def call_stop_phase2():
            phase2_outcome["reply"] = runtime.stop_turn(
                root, "stop-root-phase2", "cli", settle_timeout_seconds=5.0,
            )

        t_stop_2 = threading.Thread(target=call_stop_phase2, daemon=True)
        t_stop_2.start()
        assert stop_marked_phase2.wait(5.0)
        assert runtime.is_stopping_tree(root)
        assert not runtime.is_stopping_descendant(root)

        # Resume root's run_turn while stop_turn holds root in _stopping_counts:
        # root must run Turn B instead of silently withdrawing it.
        release_turn_b_window.set()
        assert turn_events[2].wait(5.0)
        release_stop_phase2.set()
        t_stop_2.join(5.0)
        assert not t_stop_2.is_alive()

        reply_2 = phase2_outcome["reply"]
        assert reply_2["stopped"] is False
        assert reply_2["withdrawn"] == []
        assert reply_2["settled"] is True
        assert runtime.wait(timeout=5.0)
        assert len(root_model.calls) == 3

        for msg_id in ("msg-root-turn-a", "msg-root-turn-b"):
            row, = runtime.store.query("SELECT * FROM inbox WHERE id = ?", msg_id)
            assert row["status"] == "done"
            assert not json.loads(row["payload"]).get("withdrawn")
        assert runtime.store.query("SELECT * FROM inbox WHERE status = 'queued'") == []
    finally:
        release_stop_phase1.set()
        release_turn_b_window.set()
        release_stop_phase2.set()
        runtime.wait(timeout=5.0)
        runtime.stop()
        runtime.store.close()


def test_run_turn_bails_on_pre_withdrawn_delivered_row(paths, tmp_path, monkeypatch):
    """After a timed-out tree stop unmarks descendants, run_turn's post-timeout
    status == 'done' and withdrawn guard must prevent executing a withdrawn row."""
    ws = tmp_path / "pre_withdrawn_ws"
    ws.mkdir()
    child_model = ScriptedModel([answer("Should never execute.")])
    models = {
        "root": ScriptedModel([answer("Root ready.")]),
        "child": child_model,
    }

    def session(sid, info, log=None, ask=PARK):
        return assembly.server_session(
            paths, sid, info, log=log, ask=ask, client=models[info["title"]],
            instructions=None, workspace=ws, workspace_writes=True,
            limits={"model_retry_seconds": 0},
        )

    runtime = build_runtime(
        paths, session, model="scripted", make_consent=lambda _: FakeConsent(),
    )
    runtime.start()
    entered_window = threading.Event()
    release_window = threading.Event()
    raced_rows = []
    try:
        root = send(runtime, "root", mode="workspace", workspace=str(ws))["session"]
        assert runtime.wait(timeout=5.0)

        original_run_turn = runtime.run_turn

        def paused_run_turn(sid, row, lock=None):
            if sid != root and not raced_rows:
                raced_rows.append((sid, row))
                entered_window.set()
                assert release_window.wait(5.0)
            return original_run_turn(sid, row, lock=lock)

        monkeypatch.setattr(runtime, "run_turn", paused_run_turn)

        child, problem = runtime.services["subagents"].start(
            root, runtime.harness(root), "Pre-withdrawn work.", "fresh", "child", 1,
        )
        assert problem is None and child is not None
        assert entered_window.wait(5.0)
        child_sid, raced_row = raced_rows[0]
        assert child_sid == child

        # Short settle timeout lets _stop_descendants withdraw the row, time out,
        # and unmark the tree BEFORE child's runner enters original_run_turn.
        reply = runtime.stop_turn(
            root, "stop-timeout-pre-withdrawn", "cli", settle_timeout_seconds=0.05,
        )
        assert reply["stopped"] is True
        assert reply["settled"] is False
        assert child_sid in reply["stopped_descendants"]
        assert not runtime.is_stopping_tree(child_sid)
        assert not runtime.is_stopping_descendant(child_sid)

        release_window.set()
        assert runtime.wait(timeout=5.0)
        assert len(child_model.calls) == 0

        row, = runtime.store.query("SELECT * FROM inbox WHERE id = ?", raced_row["id"])
        assert row["status"] == "done"
        assert json.loads(row["payload"]).get("withdrawn") == 1

        # Direct call with a stale 'delivered' snapshot of the withdrawn row also bails out.
        original_run_turn(child_sid, {**dict(raced_row), "status": "delivered"})
        assert len(child_model.calls) == 0
    finally:
        release_window.set()
        runtime.wait(timeout=5.0)
        runtime.stop()
        runtime.store.close()


def test_tree_stop_settles_usage_and_never_rewakes_descendant(
    paths, tmp_path, visible_dir, monkeypatch,
):
    """Stopping a 3-level tree settles interrupted steps without re-waking parents."""
    ws = visible_dir / "stop_workspace"
    ws.mkdir()
    l2_ready = ws / "l2.ready"
    l2_cmd = f"touch {l2_ready}; sleep 60"

    l1_model = ScriptedModel([
        _start_with("lvl2", task="Run long command."),
        bash("sleep 60"),
        answer("L1 should never be re-woken after tree stop."),
    ])
    models = {
        "root": ScriptedModel([
            _start_with("lvl1", task="Start lvl2."),
            bash("sleep 60"),
        ]),
        "lvl1": l1_model,
        "lvl2": ScriptedModel([
            {
                "tools": [("run_command", {"command": l2_cmd})],
                "usage": {"prompt_tokens": 500, "completion_tokens": 100},
            },
            answer("L2 should never continue after tree stop."),
        ]),
    }

    def session(sid, info, log=None, ask=PARK):
        return assembly.server_session(
            paths, sid, info, log=log, ask=ask, client=models[info["title"]],
            instructions=None, workspace=ws, workspace_writes=True,
            limits={"model_retry_seconds": 0, "command_foreground_seconds": 60},
        )

    runtime = build_runtime(
        paths, session, model="scripted", make_consent=lambda _: FakeConsent(),
    )
    subagents = runtime.services["subagents"]
    check_calls = []
    original_prepare_turn_end_fields = subagents.prepare_turn_end_fields

    def traced_prepare_turn_end_fields(sid, *args, **kwargs):
        check_calls.append(sid)
        return original_prepare_turn_end_fields(sid, *args, **kwargs)

    monkeypatch.setattr(subagents, "prepare_turn_end_fields", traced_prepare_turn_end_fields)
    runtime.start()
    try:
        root = send(runtime, "root", mode="workspace", workspace=str(ws))["session"]
        assert _wait_for(lambda: l2_ready.exists(), timeout=15.0)
        # Ensure L2 has spent past its tiny estimate before interrupting the tree.
        time.sleep(0.05)

        descendants = runtime.descendant_sessions(root)
        assert len(descendants) == 2
        by_title = {
            runtime.store.session(sid)["title"]: sid
            for sid in descendants
        }
        lvl1 = by_title["lvl1"]
        lvl2 = by_title["lvl2"]

        result = runtime.stop_turn(root, "stop-past-est", "cli", settle_timeout_seconds=10.0)
        assert result["stopped"] is True
        assert result["settled"] is True
        assert set(result["stopped_descendants"]) == {lvl1, lvl2}
        # Confirm L2's interrupted step actually exercised prepare_turn_end_fields during the stop.
        assert lvl2 in check_calls

        # Give any stray dispatch a brief window to prove nothing re-wakes.
        time.sleep(0.1)
        assert runtime.wait(timeout=5.0)

        for sid in (lvl1, lvl2):
            queued = runtime.store.query(
                "SELECT id FROM inbox WHERE session = ? AND status = 'queued'", sid,
            )
            assert queued == [], (sid, queued)
        past_notice_rows = runtime.store.query(
            "SELECT id, status FROM inbox WHERE id = ?",
            f"subagent:{lvl2}:past_estimate",
        )
        assert past_notice_rows == []
        assert "past_estimate_at" not in subagents.store.subagent(lvl2)

        for sid in (root, lvl1, lvl2):
            assert runtime.store.session(sid)["state"] == "idle", sid
        assert len(l1_model.calls) == 2
    finally:
        runtime.stop()
        runtime.store.close()


def test_tree_stop_waits_for_job_settle_end_paused_in_end_notice_and_suppresses_notice(
    paths, tmp_path, monkeypatch,
):
    """Pausing jobs.end_notice on a descendant job while stop_turn(root) runs
    must keep the job in jobs.live so stop_turn waits for settle_end, suppresses
    job:<id>:end, and never re-wakes the descendant."""
    ws = tmp_path / "paused_end_notice_ws"
    ws.mkdir()
    child_model = ScriptedModel([
        answer("Child ready."),
        answer("Child must never re-wake after tree stop."),
    ])
    models = {
        "root": ScriptedModel([answer("Root ready.")]),
        "child": child_model,
    }

    def session(sid, info, log=None, ask=PARK):
        return assembly.server_session(
            paths, sid, info, log=log, ask=ask, client=models[info["title"]],
            instructions=None, workspace=ws, workspace_writes=True,
            limits={"model_retry_seconds": 0},
        )

    runtime = build_runtime(
        paths, session, model="scripted", make_consent=lambda _: FakeConsent(),
    )
    runtime.start()
    entered_end_notice = threading.Event()
    release_end_notice = threading.Event()
    entered_wait_work = threading.Event()
    stop_done = threading.Event()
    paused_job_ids = []
    awaited_job_ids = []
    stop_outcome = {}
    try:
        root = send(runtime, "root", mode="workspace", workspace=str(ws))["session"]
        assert runtime.wait(timeout=5.0)
        child, problem = runtime.services["subagents"].start(
            root, runtime.harness(root), "Stand by.", "fresh", "child", 1,
        )
        assert problem is None and child is not None
        assert runtime.wait(timeout=5.0)
        assert len(child_model.calls) == 1

        jobs = runtime.services["jobs"]
        original_end_notice = jobs.end_notice
        original_wait_stopped_work = jobs.wait_stopped_work

        def paused_end_notice(settled, row, now):
            if row["session"] == child and not paused_job_ids:
                paused_job_ids.append(row["id"])
                entered_end_notice.set()
                assert release_end_notice.wait(5.0)
            return original_end_notice(settled, row, now)

        def traced_wait_stopped_work(handles, deadline):
            awaited_job_ids.extend(job.id for job in handles)
            entered_wait_work.set()
            return original_wait_stopped_work(handles, deadline)

        monkeypatch.setattr(jobs, "end_notice", paused_end_notice)
        monkeypatch.setattr(jobs, "wait_stopped_work", traced_wait_stopped_work)

        proc = subprocess.Popen(
            [sys.executable, "-c", "print('fast-done')"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        job_id = jobs.start(child, proc, "python3 -c fast-done")
        assert entered_end_notice.wait(5.0)
        assert paused_job_ids == [job_id]
        # Job must remain tracked in jobs.live until settle_end finishes.
        with jobs.lock:
            assert job_id in jobs.live

        def call_stop():
            try:
                stop_outcome["reply"] = runtime.stop_turn(
                    root, "stop-paused-end-notice", "cli", settle_timeout_seconds=5.0,
                )
            finally:
                stop_done.set()

        stop_thread = threading.Thread(target=call_stop, daemon=True)
        stop_thread.start()
        assert entered_wait_work.wait(5.0)
        assert job_id in awaited_job_ids
        assert runtime.is_stopping_descendant(child)
        # stop_turn must stay blocked waiting on job.thread while end_notice is paused.
        assert not stop_done.wait(0.05)
        assert stop_thread.is_alive()

        release_end_notice.set()
        stop_thread.join(5.0)
        assert not stop_thread.is_alive()

        reply = stop_outcome["reply"]
        assert reply["stopped"] is True
        assert reply["settled"] is True
        assert child in reply["stopped_descendants"]
        assert jobs.store.job(job_id)["state"] == "ended"
        with jobs.lock:
            assert job_id not in jobs.live

        assert runtime.store.query(
            "SELECT id FROM inbox WHERE id = ?", f"job:{job_id}:end",
        ) == []
        assert runtime.wait(timeout=5.0)
        assert len(child_model.calls) == 1
        assert runtime.store.session(child)["state"] == "idle"
        assert runtime.store.query(
            "SELECT id FROM inbox WHERE session = ? AND status = 'queued'", child,
        ) == []
    finally:
        release_end_notice.set()
        runtime.wait(timeout=5.0)
        runtime.stop()
        runtime.store.close()


def test_stopping_tree_refuses_send_and_suppresses_descendant_job_notices(
    paths, tmp_path, monkeypatch,
):
    """SubagentsService.send and turn_ended('waiting') refuse/suppress under an active
    tree stop, and JobsService.settle_end / check_ins suppress notices for both stopping
    descendants and directly stopped subagents while preserving user root notices."""
    from types import SimpleNamespace

    ws = tmp_path / "gate_unit_ws"
    ws.mkdir()
    models = {
        "root": ScriptedModel([answer("Root ready.")]),
        "child": ScriptedModel([answer("Child done.")]),
    }

    def session(sid, info, log=None, ask=PARK):
        return assembly.server_session(
            paths, sid, info, log=log, ask=ask, client=models[info["title"]],
            instructions=None, workspace=ws, workspace_writes=True,
            limits={"model_retry_seconds": 0},
        )

    runtime = build_runtime(
        paths, session, model="scripted", make_consent=lambda _: FakeConsent(),
    )
    try:
        root = send(runtime, "root", mode="workspace", workspace=str(ws))["session"]
        run_until_idle(runtime)
        child, problem = runtime.services["subagents"].start(
            root, runtime.harness(root), "Work.", "fresh", "child", 1, contacts=[root],
        )
        assert problem is None and child is not None
        run_until_idle(runtime)

        assert runtime.store.session(root)["started_by"] is None
        assert runtime.store.session(child)["started_by"] == "zero"

        subagents = runtime.services["subagents"]
        jobs = runtime.services["jobs"]
        now = jobs.clock()

        [ask_record] = entry_records([{"type": "ask", "ask": "ask-wait-1", "why": "rule: touch"}])
        monkeypatch.setattr(timeline, "parked_ask", lambda records, **options: ask_record)

        # Register one live job per session for settle_end and one due job per session for check_ins.
        child_end_id = "job-child-end"
        root_end_id = "job-root-end"
        child_due_id = "job-child-due"
        root_due_id = "job-root-due"
        jobs.store.add_job(child_end_id, child, "echo child", 10001, now - 5, now + 60)
        jobs.store.add_job(root_end_id, root, "echo root", 10002, now - 5, now + 60)
        jobs.store.add_job(child_due_id, child, "sleep 60", 10003, now - 30, now - 1)
        jobs.store.add_job(root_due_id, root, "sleep 60", 10004, now - 30, now - 1)
        child_job = SimpleNamespace(id=child_end_id, stopped_by=None, output_error=None)
        root_job = SimpleNamespace(id=root_end_id, stopped_by=None, output_error=None)
        with jobs.lock:
            jobs.live[child_end_id] = child_job
            jobs.live[root_end_id] = root_job

        runtime.mark_tree_stopping([root, child], descendants=[child])
        try:
            # SubagentsService.send refuses cleanly when either endpoint is in a stopping tree.
            reply_up = subagents.send(child, root, "late update")
            assert reply_up == "Not sent: This agent tree is stopping."
            reply_down = subagents.send(root, child, "late steer")
            assert reply_down == "Not sent: This agent tree is stopping."
            assert runtime.store.query(
                "SELECT id FROM inbox WHERE id LIKE 'message:%'",
            ) == []

            # SubagentsService.turn_ended(..., 'waiting') suppresses waiting notice under tree stop.
            subagents.turn_ended(child, "waiting")
            assert runtime.store.query(
                "SELECT id FROM inbox WHERE id = ?", f"subagent:{child}:ask-wait-1",
            ) == []

            # JobsService.settle_end suppresses notice for stopping descendant, delivers for root.
            jobs.ended(child_job, 0)
            assert jobs.store.job(child_end_id)["state"] == "ended"
            with jobs.lock:
                assert child_end_id not in jobs.live
            assert runtime.store.query(
                "SELECT id FROM inbox WHERE id = ?", f"job:{child_end_id}:end",
            ) == []

            jobs.ended(root_job, 0)
            assert jobs.store.job(root_end_id)["state"] == "ended"
            with jobs.lock:
                assert root_end_id not in jobs.live
            assert len(runtime.store.query(
                "SELECT id FROM inbox WHERE id = ?", f"job:{root_end_id}:end",
            )) == 1

            # JobsService.check_ins suppresses check-in notice for stopping descendant, delivers for root.
            jobs.check_ins()
            assert runtime.store.query(
                "SELECT id FROM inbox WHERE id = ?", f"job:{child_due_id}:checkin:1",
            ) == []
            assert len(runtime.store.query(
                "SELECT id FROM inbox WHERE id = ?", f"job:{root_due_id}:checkin:1",
            )) == 1
        finally:
            runtime.unmark_tree_stopping([root, child], descendants=[child])

        # Directly stopped subagent (stop root with started_by == 'zero', descendants == []):
        # settle_end, check_ins, and turn_ended('waiting') must all suppress notices.
        direct_end_id = "job-child-direct-end"
        direct_due_id = "job-child-direct-due"
        jobs.store.add_job(direct_end_id, child, "echo direct", 10005, now - 5, now + 60)
        jobs.store.add_job(direct_due_id, child, "sleep 60", 10006, now - 30, now - 1)
        direct_job = SimpleNamespace(id=direct_end_id, stopped_by=None, output_error=None)
        with jobs.lock:
            jobs.live[direct_end_id] = direct_job

        runtime.mark_tree_stopping([child], descendants=[])
        try:
            assert runtime.is_stopping_tree(child)
            assert not runtime.is_stopping_descendant(child)

            jobs.ended(direct_job, 0)
            assert jobs.store.job(direct_end_id)["state"] == "ended"
            with jobs.lock:
                assert direct_end_id not in jobs.live
            assert runtime.store.query(
                "SELECT id FROM inbox WHERE id = ?", f"job:{direct_end_id}:end",
            ) == []

            jobs.check_ins()
            assert runtime.store.query(
                "SELECT id FROM inbox WHERE id = ?", f"job:{direct_due_id}:checkin:1",
            ) == []

            subagents.turn_ended(child, "waiting")
            assert runtime.store.query(
                "SELECT id FROM inbox WHERE id = ?", f"subagent:{child}:ask-wait-1",
            ) == []
        finally:
            runtime.unmark_tree_stopping([child], descendants=[])

        # Once unmarked, turn_ended(..., 'waiting') delivers the waiting notice to root.
        subagents.turn_ended(child, "waiting")
        assert len(runtime.store.query(
            "SELECT id FROM inbox WHERE id = ?", f"subagent:{child}:ask-wait-1",
        )) == 1
    finally:
        runtime.stop()
        runtime.store.close()


def test_intersect_writable_paths_clips_explicit_parent_paths_to_workspace_child(
    tmp_path,
):
    """Explicit parent writable_paths must still be clipped to the child's workspace
    when the child's effective mode is workspace."""
    ws_parent = tmp_path / "parent_ws"
    ws_sub = ws_parent / "sub"
    sibling = tmp_path / "sibling"
    ws_sub.mkdir(parents=True)
    sibling.mkdir()

    # Full parent with explicit [sibling] spawning a workspace child in ws_sub -> empty ().
    assert confine.intersect_writable_paths(
        [str(sibling)],
        None,
        parent_mode="full",
        effective_mode="workspace",
        workspace=str(ws_sub),
    ) == ()

    # Full parent with explicit [ws_parent] spawning a workspace child in ws_parent/sub -> [ws_sub].
    assert confine.intersect_writable_paths(
        [str(ws_parent)],
        None,
        parent_mode="full",
        effective_mode="workspace",
        workspace=str(ws_sub),
    ) == (str(ws_sub.resolve()),)

    # Full parent with explicit [ws_sub] spawning a workspace child in ws_parent -> stays [ws_sub].
    assert confine.intersect_writable_paths(
        [str(ws_sub)],
        None,
        parent_mode="full",
        effective_mode="workspace",
        workspace=str(ws_parent),
    ) == (str(ws_sub.resolve()),)


def test_subagent_inherits_running_parent_workspace_not_pending_session_set(
    paths, tmp_path,
):
    """A pending session/set(workspace=other_dir) during a running parent turn must not
    leak other_dir into a child spawned mid-turn (neither handoff nor fork)."""
    ws_a = tmp_path / "ws_a"
    ws_b = tmp_path / "ws_b"
    ws_a.mkdir()
    ws_b.mkdir()
    turn_started = threading.Event()
    workspace_switched = threading.Event()
    spawned = []

    class PauseBeforeSpawnModel(ScriptedModel):
        def create(self, *args, **kwargs):
            if len(self.calls) == 1:
                turn_started.set()
                assert workspace_switched.wait(timeout=5.0)
            return super().create(*args, **kwargs)

    models = {
        "parent": PauseBeforeSpawnModel([
            answer("Turn 1 complete."),
            _start_with("child-handoff", task="Handoff work.", context="fresh"),
            _start_with("child-fork", task="Fork work.", context={"fork_from": "COMMISSIONER"}),
            answer("Both children spawned."),
        ]),
        "child-handoff": ScriptedModel([answer("handoff ok")]),
        "child-fork": ScriptedModel([answer("fork ok")]),
    }

    def session(sid, info, log=None, ask=PARK):
        bind_commissioner(models[info["title"]], sid)
        return assembly.server_session(
            paths, sid, info, log=log, ask=ask, client=models[info["title"]],
            instructions=None, workspace=info["workspace"], workspace_writes=True,
            limits={"model_retry_seconds": 0},
        )

    runtime = build_runtime(
        paths, session, model="scripted", make_consent=lambda _: FakeConsent(),
    )
    runtime.start()
    try:
        parent = send(runtime, "parent", mode="workspace", workspace=str(ws_a))["session"]
        assert runtime.wait(timeout=5.0)

        # Start Turn 2 in ws_a; pause before spawning children and queue workspace=ws_b.
        send(runtime, "spawn children", session=parent)
        assert turn_started.wait(timeout=5.0)
        set_reply = runtime.set_session(parent, workspace=str(ws_b))
        assert set_reply["next_turn"] is True
        assert runtime.store.session(parent)["workspace"] == str(ws_b.resolve())
        workspace_switched.set()
        assert runtime.wait(timeout=10.0)

        for child_sid in children(runtime, parent):
            child_row = runtime.store.session(child_sid)
            spawned.append(child_row["title"])
            assert child_row["workspace"] == str(ws_a.resolve())
            pins = json.loads(child_row["pins"])
            assert pins["ceiling"]["workspace"] == str(ws_a.resolve())
            # Also verify no pending switch in child's row points at ws_b.
            child_switch = json.loads(child_row["switch"] or "{}")
            assert child_switch.get("workspace") != str(ws_b.resolve())
        assert set(spawned) == {"child-handoff", "child-fork"}
    finally:
        workspace_switched.set()
        runtime.stop()
        runtime.store.close()


def test_subagents_rebuild_from_logs_after_deleting_state_sqlite(paths, visible_dir):
    """Deleting state.sqlite completely and restarting must rebuild multi-level subagent
    ancestry, depths, ancestor_budget_exceeded hooks, and ancestor tree stop."""
    ws = visible_dir / "rebuild_tree_ws"
    ws.mkdir()
    gc_ready = ws / "gc.ready"
    gc_block_cmd = f"touch {gc_ready}; sleep 60"

    models_phase1 = {
        "root": ScriptedModel([
            _start_with("child", task="Start grandchild.", context="fresh"),
            answer("Root done."),
        ]),
        "child": ScriptedModel([
            _start_with("grandchild", task="Do initial work.", context={"fork_from": "COMMISSIONER"}),
            answer("Child done."),
        ]),
        "grandchild": ScriptedModel([
            answer("Grandchild done."),
        ]),
    }

    def make_session_for(model_map):
        def _session(sid, info, log=None, ask=PARK):
            bind_commissioner(model_map[info["title"]], sid)
            return assembly.server_session(
                paths, sid, info, log=log, ask=ask, client=model_map[info["title"]],
                instructions=None, workspace=ws, workspace_writes=True,
                limits={"model_retry_seconds": 0, "command_foreground_seconds": 60},
            )

        return _session

    runtime1 = build_runtime(
        paths, make_session_for(models_phase1), model="scripted",
        make_consent=lambda _: FakeConsent(),
    )
    runtime1.start()
    try:
        root = runtime1.start_session({
            "title": "root",
            "source": "cli",
            "mode": "workspace",
            "workspace": str(ws),
            "budget_weighted_tokens": 50000,
        })
        send(runtime1, "build tree", session=root)
        assert runtime1.wait(timeout=15.0)
        child, = children(runtime1, root)
        grandchild, = children(runtime1, child)
        # User fork of a subagent starts a tree of its own and must NOT rebuild as a subagent.
        user_fork = runtime1.fork(child)["session"]["id"]
        assert runtime1.services["subagents"].depth(child) == 1
        assert runtime1.services["subagents"].depth(grandchild) == 2
        assert runtime1.services["subagents"].depth(user_fork) == 0
    finally:
        runtime1.stop()
        runtime1.store.close()

    # Delete state.sqlite completely and restart on fresh DB rebuilt from logs.
    for suffix in ("", "-wal", "-shm"):
        Path(f"{paths.db}{suffix}").unlink(missing_ok=True)

    models_phase2 = {
        "root": ScriptedModel([answer("Root phase 2.")]),
        "child": ScriptedModel([bash("sleep 60")]),
        "grandchild": ScriptedModel([bash(gc_block_cmd)]),
        "user-fork": ScriptedModel([answer("ok")]),
    }
    runtime2 = build_runtime(
        paths, make_session_for(models_phase2), model="scripted",
        make_consent=lambda _: FakeConsent(),
    )
    runtime2.start()
    try:
        subagents = runtime2.services["subagents"]
        assert subagents.depth(root) == 0
        assert subagents.depth(child) == 1
        assert subagents.depth(grandchild) == 2
        assert subagents.depth(user_fork) == 0
        below_ids = [row["session"] for row in subagents.below(root)]
        assert set(below_ids) == {child, grandchild}
        assert user_fork not in below_ids

        # Verify ancestor_budget_exceeded is wired on rebuilt subagent harnesses.
        gc_harness = runtime2.harness(grandchild)
        gc_use = gc_harness.tool_context["session_use"]
        assert callable(gc_use.ancestor_budget_exceeded)

        # Resume child & grandchild, then stop root -> descendants are found and reaped!
        send(runtime2, "block child", session=child)
        send(runtime2, "block grandchild", session=grandchild)
        assert _wait_for(lambda: gc_ready.exists(), timeout=15.0)

        stop_reply = runtime2.stop_turn(
            root, "stop-rebuilt-tree", "cli", settle_timeout_seconds=10.0,
        )
        assert stop_reply["stopped"] is True
        assert stop_reply["settled"] is True
        assert set(stop_reply["stopped_descendants"]) == {child, grandchild}
    finally:
        runtime2.stop()
        runtime2.store.close()


def test_parked_helper_stopped_by_ancestor_stop_and_reply_cannot_revive(
    tree_runtime, tmp_path,
):
    """Finding #8(a): a descendant helper parked on an open ask (runner is None)
    must be terminalized by ancestor stop_turn(root), closing its ask and refusing
    subsequent reply_to attempts."""
    from server.admission import Message

    ws = tmp_path / "workspace"
    ws.mkdir(exist_ok=True)
    models = {
        "Parent": ScriptedModel([
            _start_with("Parked helper", task="Ask a clarifying question and wait"),
            {"content": "Spawned helper."},
        ]),
        "Parked helper": ScriptedModel([
            {"tools": [("ask", {
                "question": "Pick a color",
                "options": ["Red", "Blue"],
            })]},
            {"content": "Should never run after ancestor stop."},
        ]),
    }
    runtime = tree_runtime(models)
    runtime.start()
    try:
        root = send(runtime, "Parent", mode="full", workspace=str(ws))["session"]
        subagents = runtime.services["subagents"]
        assert _wait_for(lambda: len(subagents.below(root)) == 1, timeout=15.0)
        child = subagents.below(root)[0]["session"]
        assert _wait_for(
            lambda: (
                runtime.store.open_ask(child) is not None
                and runtime.state(child).runner is None
                and runtime.store.session(child)["state"] == "waiting"
            ),
            timeout=15.0,
        )
        ask_id = runtime.store.open_ask(child)["id"]
        # Wait for parent to also go idle so root itself is idle while child is parked.
        assert _wait_for(lambda: runtime.state(root).runner is None, timeout=15.0)

        res = runtime.stop_turn(
            root, "stop-parked-tree", "cli", settle_timeout_seconds=10.0,
        )
        assert res["stopped"] is True
        assert res["settled"] is True
        assert child in res["stopped_descendants"]
        assert runtime.store.open_ask(child) is None
        assert runtime.store.session(child)["state"] == "idle"
        child_records = runtime.read_records(child)
        assert entries.has(child_records[-1].entry, "turn_end")
        assert child_records[-1].entry.get("outcome") == "stopped"
        # No terminal wakeup notice should be queued to root on ancestor stop.
        assert not any(
            row["id"].startswith(f"subagent:{child}:{child_records[-1].entry.id}")
            for row in runtime.store.rows(root)
        )
        # Neither message(reply_to=...) nor direct admit(reply_to=...) can revive it.
        reply_tool_msg = subagents.send(root, child, "Red", ask_id=ask_id)
        assert reply_tool_msg.startswith("Not sent:")
        with pytest.raises(Refused):
            runtime.admit(Message(
                id="revive-attempt",
                text="Red",
                session=child,
                source="cli",
                reply_to=ask_id,
            ))
        assert runtime.store.session(child)["state"] == "idle"
        assert len(runtime.read_records(child)) == len(child_records)
    finally:
        runtime.stop()
        runtime.store.close()


def test_reply_to_barrier_race_against_ancestor_stop_never_revives_child(
    tree_runtime, tmp_path, monkeypatch,
):
    """Finding #8(b): concurrent SubagentsService.send(reply_to=...) and
    Admission.admit(reply_to=...) arriving during ancestor stop must be gated by
    tree_stop_gate and refused without queuing any reply to wake on finally dispatch."""
    from server.admission import Message

    ws = tmp_path / "workspace"
    ws.mkdir(exist_ok=True)
    models = {
        "Parent": ScriptedModel([
            _start_with("Racing helper", task="Ask a question"),
            {"content": "Spawned."},
        ]),
        "Racing helper": ScriptedModel([
            {"tools": [("ask", {
                "question": "Proceed?",
                "options": ["Yes", "No"],
            })]},
            {"content": "Must never wake."},
        ]),
    }
    runtime = tree_runtime(models)
    runtime.start()
    release_stop = threading.Event()
    try:
        root = send(runtime, "Parent", mode="full", workspace=str(ws))["session"]
        subagents = runtime.services["subagents"]
        assert _wait_for(lambda: len(subagents.below(root)) == 1, timeout=15.0)
        child = subagents.below(root)[0]["session"]
        assert _wait_for(
            lambda: (
                runtime.store.open_ask(child) is not None
                and runtime.state(child).runner is None
                and runtime.state(root).runner is None
            ),
            timeout=15.0,
        )
        ask_id = runtime.store.open_ask(child)["id"]

        in_stop_descendants = threading.Event()
        orig_stop_descendants = runtime.admission._stop_descendants

        def paused_stop_descendants(*args, **kwargs):
            in_stop_descendants.set()
            assert release_stop.wait(10.0)
            return orig_stop_descendants(*args, **kwargs)

        monkeypatch.setattr(runtime.admission, "_stop_descendants", paused_stop_descendants)

        stop_box = {}

        def run_stop():
            stop_box["reply"] = runtime.stop_turn(
                root, "stop-race-reply", "cli", settle_timeout_seconds=10.0,
            )

        stop_thread = threading.Thread(target=run_stop)
        stop_thread.start()
        assert in_stop_descendants.wait(5.0)

        # While the tree is marked stopping (before _stop_descendants finishes),
        # both helper-answer endpoints must refuse immediately.
        tool_reply = subagents.send(root, child, "Yes", ask_id=ask_id)
        assert tool_reply == "Not sent: This agent tree is stopping."
        with pytest.raises(Refused, match="stopping"):
            runtime.admit(Message(
                id="raced-reply-admit",
                text="Yes",
                session=child,
                source="cli",
                reply_to=ask_id,
            ))

        release_stop.set()
        stop_thread.join(10.0)
        assert not stop_thread.is_alive()
        assert stop_box["reply"]["stopped"] is True
        assert stop_box["reply"]["settled"] is True
        assert child in stop_box["reply"]["stopped_descendants"]
        assert runtime.wait(timeout=5.0)
        assert runtime.store.open_ask(child) is None
        assert runtime.store.session(child)["state"] == "idle"
        assert not any(
            row["id"] in (f"question-answer:{ask_id}", "raced-reply-admit")
            for row in runtime.store.rows(child)
        )
    finally:
        release_stop.set()
        runtime.stop()
        runtime.store.close()


def test_start_subagent_refuses_when_active_workspace_removed_never_inherits_pending_switch(
    paths, tmp_path,
):
    """Finding #5: when a parent running in workspace A has a pending workspace switch
    to B in SQLite and A is removed/renamed mid-turn, start_subagent must refuse rather
    than falling back to B."""
    ws_a = tmp_path / "ws_a"
    ws_b = tmp_path / "ws_b"
    ws_a.mkdir()
    ws_b.mkdir()
    renamed_a = tmp_path / "ws_a_moved"
    in_turn = threading.Event()
    ready_to_spawn = threading.Event()

    class CoordinatedModel(ScriptedModel):
        def create(self, *args, **kwargs):
            if len(self.calls) == 0:
                in_turn.set()
                assert ready_to_spawn.wait(10.0)
            return super().create(*args, **kwargs)

    parent_model = CoordinatedModel([
        _start_with("child-should-not-start", task="Inspect files"),
        answer("Parent done."),
    ])
    models = {
        "Parent": parent_model,
        "child-should-not-start": ScriptedModel([answer("Must never run.")]),
    }

    def session(sid, info, log=None, ask=PARK):
        return assembly.server_session(
            paths, sid, info, log=log, ask=ask, client=models[info["title"]],
            instructions=None, workspace_writes=True,
            limits={"model_retry_seconds": 0},
        )

    runtime = build_runtime(
        paths, session, model="scripted", make_consent=lambda _: FakeConsent(),
    )
    runtime.start()
    try:
        root = send(runtime, "Parent", mode="workspace", workspace=str(ws_a))["session"]
        assert in_turn.wait(10.0)
        # Queue a pending workspace switch to B in SQLite while Turn 1 runs in A.
        set_reply = runtime.set_session(root, workspace=str(ws_b))
        assert set_reply["next_turn"] is True
        # Rename workspace A mid-turn so active sandbox workspace is no longer available.
        ws_a.rename(renamed_a)
        ready_to_spawn.set()
        assert runtime.wait(timeout=10.0)

        # Child MUST NOT have been created, and start_subagent must report unavailability.
        assert runtime.services["subagents"].below(root) == []
        results = [
            rec.entry.get("result", "")
            for rec in runtime.read_records(root)
            if entries.has(rec.entry, "tool_result")
        ]
        assert any("no longer available" in text for text in results), results
    finally:
        ready_to_spawn.set()
        runtime.stop()
        runtime.store.close()


def test_stale_timeout_callback_never_stops_next_turns_child(
    paths, tmp_path, monkeypatch,
):
    """Finding #8: a Turn 1 timeout callback paused right before stop_descendants_for_timeout
    must check expected_control under tree_stop_gate and leave Turn 2 and Turn 2's child
    completely untouched."""
    ws = tmp_path / "timeout_gen_ws"
    ws.mkdir()
    turn1_entered = threading.Event()
    turn1_release = threading.Event()
    stale_timeout_entered = threading.Event()
    stale_timeout_release = threading.Event()
    child2_started = threading.Event()
    child2_release = threading.Event()
    timeout_results = []

    from core.hooks import Hook

    class PauseAfterBudgetStepEnd(Hook):
        def __init__(self):
            self._paused = False

        def step_end(self, step):
            # Runs after BudgetLimit.step_end returned None on Turn 1, exercising
            # the real race where a late timer fires right before turn_end cancels it.
            if not self._paused:
                self._paused = True
                turn1_entered.set()
                assert turn1_release.wait(10.0)
            return None

    class ChildModel(ScriptedModel):
        def create(self, *args, **kwargs):
            child2_started.set()
            assert child2_release.wait(10.0)
            return super().create(*args, **kwargs)

    models = {
        "Parent": ScriptedModel([
            answer("Turn 1 finished cleanly."),
            _start_with("Turn2Child", task="Finish turn 2 work."),
            answer("Turn 2 finished cleanly."),
            answer("Noticed child."),
        ]),
        "Turn2Child": ChildModel([answer("Child 2 completed.")]),
    }

    def session(sid, info, log=None, ask=PARK):
        built = assembly.server_session(
            paths, sid, info, log=log, ask=ask, client=models[info["title"]],
            instructions=None, workspace=ws, workspace_writes=True,
            limits={"model_retry_seconds": 0},
        )
        if info["title"] == "Parent":
            built.hooks.hooks.append(PauseAfterBudgetStepEnd())
        return built

    runtime = build_runtime(
        paths, session, model="scripted", make_consent=lambda _: FakeConsent(),
    )
    orig_stop_timeout = runtime.admission.stop_descendants_for_timeout
    intercepted_first = []

    def paused_stop_timeout(
        sid, *, expected_control=None, stop_detail=None, settle_timeout_seconds=5.0,
    ):
        if not intercepted_first:
            intercepted_first.append(expected_control)
            stale_timeout_entered.set()
            assert stale_timeout_release.wait(10.0)
        res = orig_stop_timeout(
            sid,
            expected_control=expected_control,
            stop_detail=stop_detail,
            settle_timeout_seconds=settle_timeout_seconds,
        )
        timeout_results.append(res)
        return res

    monkeypatch.setattr(
        runtime.admission, "stop_descendants_for_timeout", paused_stop_timeout,
    )
    runtime.start()
    try:
        root = runtime.start_session({
            "title": "Parent",
            "source": "cli",
            "mode": "workspace",
            "workspace": str(ws),
            "timeout_seconds": 0.15,
        })
        send(runtime, "first turn", session=root)
        assert turn1_entered.wait(10.0)
        # Wait for Turn 1's timeout callback to fire and pause right before the gate.
        assert stale_timeout_entered.wait(10.0)
        # Let Turn 1 finish naturally BEFORE the stale timeout callback enters the gate.
        turn1_release.set()
        assert runtime.wait(timeout=10.0)

        # Remove timeout pin for Turn 2 by starting Turn 2 (or give plenty of room:
        # Turn 2 runs fast; child2 waits on child2_release).
        runtime.store.update_session(root, pins=None)
        send(runtime, "second turn", session=root)
        assert child2_started.wait(10.0)

        # Now release Turn 1's stale timeout callback while Turn 2 and Turn2Child are live!
        stale_timeout_release.set()
        assert _wait_for(lambda: len(timeout_results) == 1, timeout=5.0)
        assert timeout_results[0]["matched"] is False
        assert timeout_results[0]["stopped_descendants"] == []

        # Let Turn 2's child finish and verify both Turn 2 and Turn2Child completed cleanly.
        child2_release.set()
        assert runtime.wait(timeout=10.0)
        kids = runtime.services["subagents"].below(root)
        assert len(kids) == 1
        child_records = runtime.read_records(kids[0]["session"])
        child_ends = [r.entry for r in child_records if entries.has(r.entry, "turn_end")]
        assert len(child_ends) == 1
        assert child_ends[0].get("outcome") == "answered"
    finally:
        turn1_release.set()
        stale_timeout_release.set()
        child2_release.set()
        runtime.stop()
        runtime.store.close()


def test_timeout_timer_vs_runner_race_waits_for_descendant_stop_before_turn_exits(
    paths, tmp_path, visible_dir, monkeypatch,
):
    """When the timeout timer sets `_expired_token` and pauses before entering
    `stop_descendants_for_timeout`, the runner thread hitting `_check_timeout`
    must wait for the timer's subtree stop instead of exiting early with
    `state.running = None` and leaving descendants alive."""
    from components.subagents.service import SubagentsService
    from core.hooks import Hook
    from server.server import Server

    ws = visible_dir / "ws_timer_runner_race"
    ws.mkdir()
    parent_sid_box = [None]
    timer_before_stop = threading.Event()
    timer_release = threading.Event()
    child_stopped_before_parent_exited = []

    class PauseBeforeBudgetStepEnd(Hook):
        def step_end(self, step):
            if step.number == 1:
                # Wait until timer claimed expiry and paused before stop_descendants_for_timeout.
                assert timer_before_stop.wait(10.0)
                # Release timer shortly after runner blocks inside BudgetLimit._expire_turn.
                threading.Timer(0.15, timer_release.set).start()
            return None

    parent_model = ScriptedModel([
        {"tools": [("start_subagent", {
            "task": "Run a shell command requiring approval.",
            "context": "fresh",
            "title": "RaceChild",
        })]},
        {"content": "Should time out before this."},
    ])
    # Child parks on ask so its own timer pauses in turn_parked and it
    # stays waiting until parent's stop_descendants_for_timeout stops it.
    child_model = ScriptedModel([
        {"tools": [("ask", {
            "question": "Pick a color",
            "options": ["Red", "Blue"],
        })]},
        {"content": "child should not finish"},
    ])

    def session_factory(sid_arg, info, log=None, ask=PARK):
        is_child = info["title"] == "RaceChild"
        client = child_model if is_child else parent_model
        built = assembly.server_session(
            paths, sid_arg, info, log=log, ask=ask, client=client,
            instructions=None, workspace=ws, workspace_writes=True,
            limits={"model_retry_seconds": 0, "command_foreground_seconds": 60},
        )
        if not is_child:
            built.hooks.hooks.insert(0, PauseBeforeBudgetStepEnd())
        return built

    runtime = build_runtime(
        paths, session_factory, model="scripted", services=(SubagentsService(),),
    )
    orig_stop_for_timeout = runtime.admission.stop_descendants_for_timeout

    def paused_stop_for_timeout(sid, **kwargs):
        if sid != parent_sid_box[0]:
            return orig_stop_for_timeout(sid, **kwargs)
        timer_before_stop.set()
        assert timer_release.wait(10.0)
        res = orig_stop_for_timeout(sid, **kwargs)
        child_stopped_before_parent_exited.append(res)
        return res

    monkeypatch.setattr(
        runtime.admission, "stop_descendants_for_timeout", paused_stop_for_timeout,
    )
    runtime.start()
    try:
        server = Server(runtime, paths)
        started = server.answer({
            "message": "session/start",
            "title": "RaceParent",
            "source": "cli",
            "mode": "workspace",
            "workspace": str(ws),
            "timeout_seconds": 0.8,
        })
        assert started["ok"] is True
        parent_sid = started["session"]
        parent_sid_box[0] = parent_sid
        send(runtime, "Start child", session=parent_sid)
        assert runtime.wait(timeout=15.0)
        assert child_stopped_before_parent_exited
        assert child_stopped_before_parent_exited[0]["matched"] is True
        child_sid = runtime.services["subagents"].below(parent_sid)[0]["session"]
        assert child_sid in child_stopped_before_parent_exited[0]["stopped_descendants"]
        parent_records = runtime.read_records(parent_sid)
        parent_ends = [
            r for r in parent_records if entries.has(r.entry, "turn_end")
        ]
        assert parent_ends
        assert parent_ends[0].entry.get("outcome") == "timed_out"
        assert runtime.store.session(child_sid)["state"] == "idle"
    finally:
        timer_release.set()
        runtime.stop()
        runtime.store.close()


def test_timeout_timer_wins_before_park_aborts_ask_and_stops_descendants(
    paths, tmp_path, visible_dir, monkeypatch,
):
    """P0 #8 ordering A: when the timeout timer claims expiry right before the
    root parks on ask, `_claim_park` aborts the ask without deadlocking,
    root settles as `timed_out` with zero open ask, and descendants are stopped."""
    from components.subagents.service import SubagentsService
    from components.usage.hooks import BudgetLimit
    from server.server import Server

    ws = visible_dir / "ws_timer_wins_park"
    ws.mkdir()
    parent_sid_box = [None]
    timer_claimed = threading.Event()
    timer_release = threading.Event()
    stop_results = []

    parent_model = ScriptedModel([
        {"tools": [("start_subagent", {
            "task": "Ask the user a question.",
            "context": "fresh",
            "title": "TimerWinsChild",
        })]},
        {"tools": [("ask", {
            "question": "Should this park?",
            "options": ["Yes", "No"],
        })]},
        {"content": "Should never run."},
    ])
    child_model = ScriptedModel([
        {"tools": [("ask", {
            "question": "Child waiting",
            "options": ["A", "B"],
        })]},
        {"content": "child should not finish"},
    ])

    def session_factory(sid_arg, info, log=None, ask=PARK):
        is_child = info["title"] == "TimerWinsChild"
        client = child_model if is_child else parent_model
        built = assembly.server_session(
            paths, sid_arg, info, log=log, ask=ask, client=client,
            instructions=None, workspace=ws, workspace_writes=True,
            limits={"model_retry_seconds": 0, "command_foreground_seconds": 60},
        )
        if not is_child:
            budget_hook = next(h for h in built.hooks.hooks if isinstance(h, BudgetLimit))
            orig_claim_park = budget_hook._claim_park

            def synced_claim_park(turn):
                # Hold right before `_claim_park` until timer has claimed `_expired_token`
                # and is blocked before `stop_descendants_for_timeout`.
                assert timer_claimed.wait(10.0)
                threading.Timer(0.1, timer_release.set).start()
                return orig_claim_park(turn)

            budget_hook._claim_park = synced_claim_park
        return built

    runtime = build_runtime(
        paths, session_factory, model="scripted", services=(SubagentsService(),),
    )
    orig_stop_for_timeout = runtime.admission.stop_descendants_for_timeout

    def paused_stop_for_timeout(sid, **kwargs):
        if sid != parent_sid_box[0]:
            return orig_stop_for_timeout(sid, **kwargs)
        timer_claimed.set()
        assert timer_release.wait(10.0)
        res = orig_stop_for_timeout(sid, **kwargs)
        stop_results.append(res)
        return res

    monkeypatch.setattr(
        runtime.admission, "stop_descendants_for_timeout", paused_stop_for_timeout,
    )
    runtime.start()
    try:
        server = Server(runtime, paths)
        started = server.answer({
            "message": "session/start",
            "title": "TimerWinsParent",
            "source": "cli",
            "mode": "workspace",
            "workspace": str(ws),
            "timeout_seconds": 0.6,
        })
        assert started["ok"] is True
        parent_sid = started["session"]
        parent_sid_box[0] = parent_sid
        send(runtime, "Spawn child then ask", session=parent_sid)
        assert runtime.wait(timeout=15.0)
        assert stop_results
        assert stop_results[0]["matched"] is True
        child_sid = runtime.services["subagents"].below(parent_sid)[0]["session"]
        assert child_sid in stop_results[0]["stopped_descendants"]
        assert runtime.store.open_ask(parent_sid) is None
        assert runtime.store.session(parent_sid)["state"] == "idle"
        assert runtime.store.session(child_sid)["state"] == "idle"
        parent_records = runtime.read_records(parent_sid)
        assert not any(entries.has(r.entry, "ask") for r in parent_records)
        parent_ends = [r for r in parent_records if entries.has(r.entry, "turn_end")]
        assert len(parent_ends) == 1
        assert parent_ends[0].entry.get("outcome") == "timed_out"
    finally:
        timer_release.set()
        runtime.stop()
        runtime.store.close()


def test_park_wins_before_timeout_timer_leaves_descendants_untouched(
    paths, tmp_path, visible_dir, monkeypatch,
):
    """P0 #8 ordering B: when `_claim_park` wins before the racing timer callback
    acquires `BudgetLimit._lock`, root parks as `waiting` and the racing timer
    becomes a no-op without stopping descendants."""
    from components.subagents.service import SubagentsService
    from components.usage.hooks import BudgetLimit
    from server.server import Server

    ws = visible_dir / "ws_park_wins_timer"
    ws.mkdir()
    parent_sid_box = [None]
    parent_parked = threading.Event()
    timer_finished = threading.Event()
    timeout_stop_calls = []

    parent_model = ScriptedModel([
        {"tools": [("start_subagent", {
            "task": "Ask the user a question.",
            "context": "fresh",
            "title": "ParkWinsChild",
        })]},
        {"tools": [("ask", {
            "question": "Pick an option",
            "options": ["One", "Two"],
        })]},
        {"content": "Parent finished."},
    ])
    child_model = ScriptedModel([
        {"tools": [("ask", {
            "question": "Child waiting",
            "options": ["X", "Y"],
        })]},
        {"content": "Child finished."},
    ])

    def session_factory(sid_arg, info, log=None, ask=PARK):
        is_child = info["title"] == "ParkWinsChild"
        client = child_model if is_child else parent_model
        built = assembly.server_session(
            paths, sid_arg, info, log=log, ask=ask, client=client,
            instructions=None, workspace=ws, workspace_writes=True,
            limits={"model_retry_seconds": 0, "command_foreground_seconds": 60},
        )
        if not is_child:
            budget_hook = next(h for h in built.hooks.hooks if isinstance(h, BudgetLimit))
            orig_trigger = budget_hook._trigger_timeout
            orig_turn_start = budget_hook.turn_start

            def delayed_trigger(turn, token):
                # Force the timer callback to run right AFTER parking won `_lock`.
                assert parent_parked.wait(10.0)
                try:
                    return orig_trigger(turn, token)
                finally:
                    timer_finished.set()

            def hooked_turn_start(turn):
                orig_turn_start(turn)
                # Spawn a racing thread using the exact pre-park token so even if
                # `timer.cancel()` stopped the OS timer, we test the real race!
                with budget_hook._lock:
                    token = budget_hook._turn_token
                threading.Thread(
                    target=delayed_trigger, args=(turn, token), daemon=True,
                ).start()

            budget_hook.turn_start = hooked_turn_start
        return built

    runtime = build_runtime(
        paths, session_factory, model="scripted", services=(SubagentsService(),),
    )
    orig_stop_for_timeout = runtime.admission.stop_descendants_for_timeout

    def spy_stop_for_timeout(sid, **kwargs):
        if sid == parent_sid_box[0]:
            timeout_stop_calls.append(sid)
        return orig_stop_for_timeout(sid, **kwargs)

    monkeypatch.setattr(
        runtime.admission, "stop_descendants_for_timeout", spy_stop_for_timeout,
    )
    runtime.start()
    try:
        server = Server(runtime, paths)
        started = server.answer({
            "message": "session/start",
            "title": "ParkWinsParent",
            "source": "cli",
            "mode": "workspace",
            "workspace": str(ws),
            "timeout_seconds": 5.0,
        })
        assert started["ok"] is True
        parent_sid = started["session"]
        parent_sid_box[0] = parent_sid
        send(runtime, "Spawn child then park", session=parent_sid)
        assert _wait_for(lambda: runtime.store.open_ask(parent_sid) is not None, timeout=10.0)
        child_sid = runtime.services["subagents"].below(parent_sid)[0]["session"]
        assert _wait_for(lambda: runtime.store.open_ask(child_sid) is not None, timeout=10.0)

        # Release the racing timer callback with the pre-park turn token.
        parent_parked.set()
        assert timer_finished.wait(10.0)

        assert timeout_stop_calls == []
        assert runtime.store.session(parent_sid)["state"] == "waiting"
        assert runtime.store.open_ask(parent_sid) is not None
        assert runtime.store.session(child_sid)["state"] == "waiting"
        assert runtime.store.open_ask(child_sid) is not None
    finally:
        parent_parked.set()
        runtime.stop()
        runtime.store.close()
