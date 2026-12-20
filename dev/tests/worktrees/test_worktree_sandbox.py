"""Real-bwrap Option A confinement tests for managed linked Git worktrees."""

from operating_system.linux import sandbox as linux
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

import paths
from components.sandbox import sandbox
from components.sandbox.sandbox import Outside, Sandbox, SandboxError, Unsandboxed
from components.worktrees.worktree import create_worktree
from confinement import bound_initial_writable_paths, normalize_writable_paths


def _git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    )


def _init_repo(path):
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-b", "main")
    _git(path, "config", "user.email", "test@example.com")
    _git(path, "config", "user.name", "Test User")
    (path / "shared.txt").write_text("base\n")
    (path / "sub").mkdir()
    (path / "sub" / "nested.txt").write_text("nested\n")
    _git(path, "add", ".")
    _git(path, "commit", "-m", "initial")


def _run_in_sandbox(box, script):
    cmd = linux.command(box.prepare(["/bin/sh", "-c", script]))
    return subprocess.run(
        cmd,
        env=box.env(),
        capture_output=True,
        text=True,
        timeout=15,
    )


def test_parallel_worktrees_bwrap_confinement_and_erofs_boundaries(tmp_path, monkeypatch):
    zero_home = tmp_path / "zero-home"
    zero_home.mkdir(mode=0o700)
    monkeypatch.setenv("ZERO_HOME", str(zero_home))
    (zero_home / "custody").mkdir()
    (zero_home / "custody" / "auth.json").write_text("SECRET_CUSTODY")
    (zero_home / "state").mkdir()
    (zero_home / "state" / "state.sqlite").write_text("SECRET_STATE")
    (zero_home / "app-token").write_text("SECRET_TOKEN")

    # Place the source repo at depth 1 under /tmp (outside deep pytest tmpfs covers)
    # so the main checkout is directly under `--ro-bind / /` and proves true EROFS.
    repo = Path(tempfile.mkdtemp(prefix="zero-wt-repo-"))
    try:
        _init_repo(repo)
        wt_root = paths.worktrees_folder()
        wt1 = create_worktree(repo, wt_root, worktree_spec=True, short_id="aaaa1111")
        wt2 = create_worktree(repo, wt_root, worktree_spec=True, short_id="bbbb2222")

        box1 = Sandbox(
            wt1.path,

            managed_worktree=wt1.to_dict(),
            allow_network=False,
        )
        box2 = Sandbox(
            wt2.path,

            managed_worktree=wt2.to_dict(),
            allow_network=False,
        )

        # Parallel overlapping edits to the same file in both worktrees succeed independently.
        r1 = _run_in_sandbox(box1, "printf 'from-wt1\\n' > shared.txt && cat shared.txt")
        r2 = _run_in_sandbox(box2, "printf 'from-wt2\\n' > shared.txt && cat shared.txt")
        assert r1.returncode == 0 and r1.stdout.strip() == "from-wt1"
        assert r2.returncode == 0 and r2.stdout.strip() == "from-wt2"
        assert (repo / "shared.txt").read_text() == "base\n"
        assert (Path(wt1.path) / "shared.txt").read_text() == "from-wt1\n"
        assert (Path(wt2.path) / "shared.txt").read_text() == "from-wt2\n"

        # git status and git diff succeed inside the worktree sandbox.
        git_read = _run_in_sandbox(box1, "git status --short && git diff shared.txt")
        assert git_read.returncode == 0, git_read.stderr
        assert "M shared.txt" in git_read.stdout
        assert "+from-wt1" in git_read.stdout

        # git add fails because shared .git/objects is read-only.
        git_add = _run_in_sandbox(box1, "git add shared.txt")
        assert git_add.returncode != 0

        # Main checkout working tree is read-only (EROFS).
        main_write = _run_in_sandbox(box1, f"echo hack > '{repo}/shared.txt'")
        assert main_write.returncode != 0
        assert "Read-only file system" in main_write.stderr
        assert (repo / "shared.txt").read_text() == "base\n"

        # Sibling worktree and ZERO_HOME secrets are hidden (ENOENT).
        hidden_probe = _run_in_sandbox(
            box1,
            f"test ! -e '{wt2.path}' && test ! -e '{zero_home}/custody/auth.json' "
            f"&& test ! -e '{zero_home}/state/state.sqlite' && test ! -e '{zero_home}/app-token'",
        )
        assert hidden_probe.returncode == 0, hidden_probe.stderr

        # Existing protected files and shared .git metadata fail with strict EROFS.
        erofs_targets = [
            f"{wt1.path}/.git",
            f"{wt1.admin_dir}/gitdir",
            f"{wt1.admin_dir}/commondir",
            f"{wt1.common_dir}/objects/probe",
            f"{wt1.common_dir}/refs/heads/probe",
            f"{wt1.common_dir}/hooks/probe",
            f"{wt1.common_dir}/config",
            f"{wt1.common_dir}/packed-refs",
        ]
        for target in erofs_targets:
            res = _run_in_sandbox(box1, f"echo x >> '{target}'")
            assert res.returncode != 0, f"expected write failure on {target}"
            assert "Read-only file system" in res.stderr, f"expected EROFS on {target}, got: {res.stderr}"

        # Workspace instructions are ordinary files. Only the external admin config stays sealed.
        assert "ZERO.md" not in git_read.stdout
        made = _run_in_sandbox(box1, "echo hello > ZERO.md && git status --short")
        assert made.returncode == 0 and "?? ZERO.md" in made.stdout
        assert (Path(wt1.path) / "ZERO.md").read_text() == "hello\n"
        res = _run_in_sandbox(box1, f"echo x >> '{wt1.admin_dir}/config.worktree'")
        assert res.returncode != 0
        assert "Read-only file system" in res.stderr or "Permission denied" in res.stderr
        assert not (Path(wt1.admin_dir) / "config.worktree").exists()

        # When config.worktree already exists (0644), writes fail with strict EROFS.
        cw = Path(wt1.admin_dir) / "config.worktree"
        cw.write_text("# worktree config\n")
        res_cw = _run_in_sandbox(box1, f"echo x >> '{cw}'")
        assert res_cw.returncode != 0 and "Read-only file system" in res_cw.stderr
        assert cw.read_text() == "# worktree config\n"
    finally:
        shutil.rmtree(repo, ignore_errors=True)


def test_read_only_and_without_changes_and_narrowed_writable_paths(tmp_path, monkeypatch):
    zero_home = tmp_path / "zero-home"
    zero_home.mkdir(mode=0o700)
    monkeypatch.setenv("ZERO_HOME", str(zero_home))

    repo = tmp_path / "repo"
    _init_repo(repo)
    wt = create_worktree(repo, paths.worktrees_folder(), worktree_spec=True, short_id="cccc3333")
    wt_sub = Path(wt.path) / "sub"

    # Read-only sandbox can read worktree but cannot write worktree or admin dir.
    ro_box = Sandbox(wt.path, read_only=True, managed_worktree=wt.to_dict())
    read_res = _run_in_sandbox(ro_box, "cat shared.txt")
    assert read_res.returncode == 0 and read_res.stdout.strip() == "base"
    write_wt = _run_in_sandbox(ro_box, "echo nope > shared.txt")
    assert write_wt.returncode != 0 and "Read-only file system" in write_wt.stderr
    write_admin = _run_in_sandbox(ro_box, f"echo nope > '{wt.admin_dir}/index.lock'")
    assert write_admin.returncode != 0 and "Read-only file system" in write_admin.stderr

    # Narrowed writable_paths inside own worktree allows sub/ only.
    narrow_box = Sandbox(
        wt.path,
        writable_paths=[str(wt_sub)],
        managed_worktree=wt.to_dict(),
    )
    ok_sub = _run_in_sandbox(narrow_box, "echo ok > sub/nested.txt")
    assert ok_sub.returncode == 0, ok_sub.stderr
    ro_top = _run_in_sandbox(narrow_box, "echo nope > shared.txt")
    assert ro_top.returncode != 0 and "Read-only file system" in ro_top.stderr

    # without_changes() stays readable and strictly read-only (EROFS or seccomp EPERM).
    wc = narrow_box.without_changes()
    assert wc is not None
    wc_read = _run_in_sandbox(wc, "cat sub/nested.txt")
    assert wc_read.returncode == 0 and wc_read.stdout.strip() == "ok"
    wc_write = _run_in_sandbox(wc, "echo nope > sub/nested.txt")
    assert wc_write.returncode != 0
    assert (
        "Read-only file system" in wc_write.stderr
        or "Operation not permitted" in wc_write.stderr
    )

    # confinement accepts own worktree subpath and refuses sibling/custody.
    wt2 = create_worktree(repo, paths.worktrees_folder(), worktree_spec=True, short_id="dddd4444")
    assert normalize_writable_paths(
        [str(wt_sub)], extra_forbidden=(zero_home,), allowed_worktree=wt.path,
    ) == (str(wt_sub),)
    with pytest.raises(ValueError, match="protected folder"):
        normalize_writable_paths(
            [wt2.path], extra_forbidden=(zero_home,), allowed_worktree=wt.path,
        )


def test_post_admission_swap_or_symlink_fails_closed(tmp_path, monkeypatch):
    zero_home = tmp_path / "zero-home"
    zero_home.mkdir(mode=0o700)
    monkeypatch.setenv("ZERO_HOME", str(zero_home))

    repo = tmp_path / "repo"
    _init_repo(repo)
    wt = create_worktree(repo, paths.worktrees_folder(), worktree_spec=True, short_id="eeee5555")

    # 1. Swapping worktree_path inode after admission -> SandboxError.
    box1 = Sandbox(wt.path, managed_worktree=wt.to_dict())
    backup_wt = tmp_path / "wt-backup"
    shutil.move(wt.path, backup_wt)
    Path(wt.path).mkdir()
    (Path(wt.path) / ".git").write_text(f"gitdir: {wt.admin_dir}\n")
    with pytest.raises(SandboxError, match="changed after admission"):
        linux.command(box1.prepare(["/bin/true"]))
    shutil.rmtree(wt.path)
    shutil.move(backup_wt, wt.path)

    # 2. Swapping admin_dir inode after admission -> SandboxError.
    box2 = Sandbox(wt.path, managed_worktree=wt.to_dict())
    backup_admin = tmp_path / "admin-backup"
    shutil.move(wt.admin_dir, backup_admin)
    Path(wt.admin_dir).mkdir()
    with pytest.raises(SandboxError, match="changed after admission"):
        linux.command(box2.prepare(["/bin/true"]))
    shutil.rmtree(wt.admin_dir)
    shutil.move(backup_admin, wt.admin_dir)

    # 3. Replacing .git pointer with symlink after admission -> SandboxError.
    box3 = Sandbox(wt.path, managed_worktree=wt.to_dict())
    git_file = Path(wt.path) / ".git"
    saved_git = git_file.read_text()
    git_file.unlink()
    target_file = tmp_path / "fake-git-pointer"
    target_file.write_text(saved_git)
    os.symlink(target_file, git_file)
    with pytest.raises(SandboxError, match="changed after admission"):
        linux.command(box3.prepare(["/bin/true"]))
    git_file.unlink()
    git_file.write_text(saved_git)

    # 4. Custody inside worktree path is refused at construction.
    monkeypatch.setenv("ZERO_CUSTODY_DIR", str(Path(wt.path) / "custody"))
    with pytest.raises(ValueError, match="custody"):
        Sandbox(wt.path, managed_worktree=wt.to_dict())


def test_persisted_identity_symlink_root_and_git_linkage_checked_at_init(tmp_path, monkeypatch):
    zero_home = tmp_path / "zero-home"
    zero_home.mkdir(mode=0o700)
    monkeypatch.setenv("ZERO_HOME", str(zero_home))

    repo = tmp_path / "repo"
    _init_repo(repo)
    wt = create_worktree(repo, paths.worktrees_folder(), worktree_spec=True, short_id="1234abcd")

    # Tampered persisted path_identity fails fresh Sandbox construction (across restarts).
    bad_meta = {**wt.to_dict(), "path_identity": [0, 0]}
    with pytest.raises(ValueError, match="identity"):
        Sandbox(wt.path, managed_worktree=bad_meta)

    # Tampered <admin_dir>/gitdir back-pointer fails both init and command().
    box = Sandbox(wt.path, managed_worktree=wt.to_dict())
    admin_gitdir = Path(wt.admin_dir) / "gitdir"
    saved = admin_gitdir.read_text()
    admin_gitdir.write_text(str(repo / ".git") + "\n")
    try:
        with pytest.raises(SandboxError, match="changed after admission"):
            linux.command(box.prepare(["/bin/true"]))
        with pytest.raises(ValueError, match="point back"):
            Sandbox(wt.path, managed_worktree=wt.to_dict())
    finally:
        admin_gitdir.write_text(saved)

    # Symlinked ZERO_HOME/worktrees is rejected at Sandbox init.
    wt_root = paths.worktrees_folder()
    moved = tmp_path / "moved-worktrees"
    shutil.move(wt_root, moved)
    os.symlink(moved, wt_root)
    try:
        with pytest.raises(ValueError, match="symlink"):
            Sandbox(wt.path, managed_worktree=wt.to_dict())
    finally:
        wt_root.unlink()
        shutil.move(moved, wt_root)


@pytest.fixture
def managed_checkout(tmp_path, monkeypatch):
    home = tmp_path / "zero-home"
    home.mkdir(mode=0o700)
    monkeypatch.setenv("ZERO_HOME", str(home))
    (home / "custody").mkdir()
    (home / "custody" / "note").write_text("private")
    repo = tmp_path / "repo"
    _init_repo(repo)
    wt = create_worktree(repo, paths.worktrees_folder(), worktree_spec=True, short_id="aaa1bbb2")
    return home, repo, wt


def host_boxes(wt):
    options = {"managed_worktree": wt.to_dict()}
    return {
        "full": Unsandboxed(wt.path, **options),
        "outside": Outside(wt.path, sandbox=Sandbox(wt.path, **options)),
    }


def test_only_unpinned_host_calls_leave_shared_git_metadata_writable(managed_checkout, monkeypatch):
    home, repo, wt = managed_checkout
    monkeypatch.setattr(linux, "check_full_wrapper", lambda *args: None)
    monkeypatch.setattr(linux, "require_bwrap", lambda: "bwrap")
    common = str(repo / ".git")
    for box in host_boxes(wt).values():
        args = linux.command(box.prepare(["true"]))
        assert common not in args
        assert str(home) not in args and "--tmpfs" not in args
        assert args[args.index(str(wt.path)) - 1] == "--chdir"
    narrow = Sandbox(wt.path, managed_worktree=wt.to_dict(), writable_paths=[str(wt.path)])
    args = linux.command(narrow.prepare(["true"]))
    assert args[args.index(common) - 1] == "--ro-bind"


@pytest.mark.parametrize("mode", ["full", "outside"])
def test_unpinned_host_call_can_commit_and_read_sibling_and_custody(managed_checkout, mode):
    home, repo, wt = managed_checkout
    sibling = create_worktree(repo, paths.worktrees_folder(), worktree_spec=True, short_id="aaa1bbb3")
    box = host_boxes(wt)[mode]
    result = _run_in_sandbox(box, (
        f"grep -q private '{home}/custody/note' && grep -q base '{sibling.path}/shared.txt' && "
        "echo changed > shared.txt && git add shared.txt && git commit -m changed"
    ))
    assert result.returncode == 0, result.stderr
    assert _git(wt.path, "log", "-1", "--format=%s").stdout.strip() == "changed"
    assert _git(repo, "log", "-1", "--format=%s").stdout.strip() == "initial"
    assert (repo / "shared.txt").read_text() == "base\n"
    assert (home / "custody" / "note").read_text() == "private"


def test_narrowed_workspace_subdir_and_full_mode_writable_paths_ceiling(tmp_path, monkeypatch):
    zero_home = tmp_path / "zero-home"
    zero_home.mkdir(mode=0o700)
    monkeypatch.setenv("ZERO_HOME", str(zero_home))

    repo = tmp_path / "repo"
    _init_repo(repo)
    wt = create_worktree(repo, paths.worktrees_folder(), worktree_spec=True, short_id="9876fedc")
    wt_sub = Path(wt.path) / "sub"

    # Narrowed workspace subdir with writable_paths=None keeps wt root read-only.
    sub_box = Sandbox(wt_sub, managed_worktree=wt.to_dict())
    ok_sub = _run_in_sandbox(sub_box, "echo sub-edit > nested.txt && cat nested.txt")
    assert ok_sub.returncode == 0 and ok_sub.stdout.strip() == "sub-edit"
    ro_parent = _run_in_sandbox(sub_box, f"echo bad > '{wt.path}/shared.txt'")
    assert ro_parent.returncode != 0 and "Read-only file system" in ro_parent.stderr

    # bound_initial_writable_paths enforces managed worktree ceiling even in mode="full".
    with pytest.raises(ValueError, match="managed worktree"):
        bound_initial_writable_paths(
            [str(repo)],
            mode="full",
            confinement=None,
            workspace=wt.path,
            extra_forbidden=(zero_home,),
            allowed_worktree=wt.path,
        )
    # Sandbox also rejects explicit writable_paths outside wt.path.
    with pytest.raises(ValueError, match="managed worktree"):
        Sandbox(wt.path, writable_paths=[str(repo)], managed_worktree=wt.to_dict())


@pytest.mark.parametrize("read_only", [False, True])
def test_managed_worktree_allows_unrelated_paths_and_rejects_bound_custody(tmp_path, monkeypatch, read_only):
    zero_home = tmp_path / "zero-home"
    zero_home.mkdir(mode=0o700)
    monkeypatch.setenv("ZERO_HOME", str(zero_home))
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_repo(repo)
    wt = create_worktree(repo, paths.worktrees_folder(), worktree_spec=True, short_id="55aa66bb")
    box = Sandbox(wt.path, read_only=read_only, managed_worktree=wt.to_dict())
    custody = Path(wt.path) / "private"
    custody.mkdir()
    (custody / "sample").write_text("private")
    monkeypatch.setenv("ZERO_CUSTODY_DIR", str(custody))
    result = _run_in_sandbox(box, "git status && cat private/sample && echo x > private/write")
    assert "private" in result.stdout and (result.returncode == 0) is not read_only
    assert (custody / "write").exists() is not read_only
    with pytest.raises(ValueError, match="custody"):
        Sandbox(wt.path, read_only=read_only, managed_worktree=wt.to_dict())


def test_ask_mode_writable_paths_contract_across_shell_and_files(tmp_path, monkeypatch):
    import assembly
    from components.files import tool as files_tool
    from components.sandbox.sandbox import Outside
    from components.shell import tool as shell_tool

    zero_home = tmp_path / "zero-home"
    zero_home.mkdir(mode=0o700)
    monkeypatch.setenv("ZERO_HOME", str(zero_home))
    p = paths.Paths(zero_home)
    p.make()
    (zero_home / "models.toml").write_text("[ollama]\ncontext_window = 128000\n")

    repo = tmp_path / "repo"
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    try:
        _init_repo(repo)
        wt = create_worktree(repo, paths.worktrees_folder(), worktree_spec=True, short_id="a5a5b6b6")
        wt_sub = Path(wt.path) / "sub"

        def build_ask_session(sid, writable_paths):
            pins = {"managed_worktree": wt.to_dict()}
            if writable_paths is not None:
                pins["writable_paths"] = writable_paths
            info = {
                "id": sid,
                "model": "scripted",
                "workspace": wt.path,
                "mode": "workspace",
                "network": "off",
                "pins": pins,
            }
            return assembly.server_session(p, sid, info)

        def call_bash(sess, cmd, *, outside_sandbox=True):
            ctx = sess.tool_context
            return shell_tool.run_command(
                cmd,
                outside_sandbox=outside_sandbox,
                reason="test",
                sandbox=ctx["sandbox"],
                outside=ctx["outside"],
                limits=ctx["limits"],
            )

        def call_write(sess, path, content, *, outside_sandbox=True):
            ctx = sess.tool_context
            return files_tool.write_file(
                str(path),
                content,
                outside_sandbox=outside_sandbox,
                reason="test",
                sandbox=ctx["sandbox"],
                outside=ctx["outside"],
                write_sandbox=ctx.get("write_sandbox"),
                files=ctx.get("files"),
                limits=ctx["limits"],
            )

        # 1. ask + writable_paths=None -> outside is Outside (leaves bwrap on approved calls).
        sess_open = build_ask_session("ask-open", None)
        assert isinstance(sess_open.tool_context["outside"], Outside)
        shell_open = call_bash(sess_open, f"printf 'ok-shell' > '{outside_dir}/sh.txt'")
        assert (outside_dir / "sh.txt").read_text() == "ok-shell", shell_open
        file_open = call_write(sess_open, outside_dir / "file.txt", "ok-file")
        assert (outside_dir / "file.txt").read_text() == "ok-file", file_open

        # 2. ask + writable_paths=[] -> outside stays read-only Sandbox on managed worktree.
        sess_ro = build_ask_session("ask-ro", [])
        assert isinstance(sess_ro.tool_context["outside"], Sandbox)
        assert sess_ro.tool_context["outside"].read_only is True
        res_ro_sh = call_bash(sess_ro, f"echo nope > '{wt.path}/shared.txt'")
        assert (Path(wt.path) / "shared.txt").read_text() == "base\n", res_ro_sh
        res_ro_file = call_write(sess_ro, Path(wt.path) / "shared.txt", "blocked")
        assert (Path(wt.path) / "shared.txt").read_text() == "base\n", res_ro_file

        # 3. ask + writable_paths=[wt_sub] -> outside stays confined to wt_sub for shell & files.
        sess_sub = build_ask_session("ask-sub", [str(wt_sub)])
        assert isinstance(sess_sub.tool_context["outside"], Sandbox)
        call_bash(sess_sub, f"printf 'sub-sh' > '{wt_sub}/sh.txt'")
        assert (wt_sub / "sh.txt").read_text() == "sub-sh"
        call_write(sess_sub, wt_sub / "file.txt", "sub-file")
        assert (wt_sub / "file.txt").read_text() == "sub-file"
        # Parent wt root and outside_dir remain strictly read-only.
        call_bash(sess_sub, f"echo nope > '{outside_dir}/blocked.txt'")
        assert not (outside_dir / "blocked.txt").exists()
        call_write(sess_sub, outside_dir / "blocked_file.txt", "blocked")
        assert not (outside_dir / "blocked_file.txt").exists()
        call_write(sess_sub, Path(wt.path) / "shared.txt", "blocked")
        assert (Path(wt.path) / "shared.txt").read_text() == "base\n"
    finally:
        shutil.rmtree(repo, ignore_errors=True)
        shutil.rmtree(outside_dir, ignore_errors=True)


def test_environment_line_matches_verbatim_contract(tmp_path, monkeypatch):
    zero_home = tmp_path / "zero-home"
    zero_home.mkdir(mode=0o700)
    monkeypatch.setenv("ZERO_HOME", str(zero_home))

    repo = tmp_path / "repo"
    _init_repo(repo)
    wt = create_worktree(repo, paths.worktrees_folder(), worktree_spec=True, short_id="ffff6666")
    box = Sandbox(wt.path, managed_worktree=wt.to_dict(), allow_network=True)
    line = box.environment_line()
    expected_prefix = (
        "sandbox: on. The system is read-only, /tmp included; only this "
        f"session's managed Git worktree ({wt.path}), its Git worktree admin "
        f"folder ({wt.admin_dir}), and this session's scratch folder, $TMPDIR "
        f"({box.private_tmp()}), are writable; "
    )
    assert line.startswith(expected_prefix)
    assert (
        "the worktree index is writable while the main checkout, sibling "
        "worktrees, and shared Git objects, refs, hooks, and config "
        "(.git/objects, .git/refs, .git/hooks, .git/config) are read-only;"
    ) in line
