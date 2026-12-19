"""Exercise the runner's actual command admission policy."""

import operating_system
from dev.native.sandbox_cases import exercise_files, exercise_network, exercise_stdio


def test_command_admission(tmp_path):
    caps = operating_system.probe().sandbox
    assert caps.engine == "bwrap"
    if not caps.modes:
        from apps.mcp.prompts import advertised
        assert caps.problem and caps.unavailable("workspace", "on")
        assert all("mode" not in tool["inputSchema"]["properties"] for tool in advertised(caps))
        print(f"Host denied the namespace trial. Verified fail-closed admission: {caps.problem}")
        return
    exercise_stdio(tmp_path)
    exercise_files(tmp_path)
    exercise_network(tmp_path)


def test_bubblewrap_mounts_only_the_bound_paths_after_the_workspace(tmp_path):
    """Check the actual argument order even on hosts which reject user namespaces."""
    from components.sandbox.sandbox import Sandbox
    from operating_system.linux import sandbox
    from paths import ControlPaths

    ordinary = tmp_path / ".one"
    ordinary.mkdir()
    control = ControlPaths(*(ordinary / name for name in ("active", "runtime", "credentials")))
    for folder in control:
        folder.mkdir()
    shares = (control.home / "skills", control.home / "attachments" / "session")
    for folder in shares:
        folder.mkdir(parents=True)
    for read_only in (True, False):
        box = Sandbox(ordinary, read_only=read_only, control_paths=control, shown=shares)
        argv = sandbox.command(box.prepare(["/bin/true"]))
        covers = [index for index, arg in enumerate(argv) if arg == "--tmpfs"]
        assert {argv[index + 1] for index in covers} == set(map(str, control))
        if not read_only:
            start = argv.index(str(ordinary))
            assert argv[start - 1:start + 2] == ["--bind", str(ordinary), str(ordinary)]
            assert start < min(covers)
        for share in shares:
            start = argv.index(str(share))
            assert argv[start - 1:start + 2] == ["--ro-bind-try", str(share), str(share)]
            assert max(covers) < start
        sealed = {argv[i + 1] for i, arg in enumerate(argv) if arg == "--remount-ro" and i > max(covers)}
        assert sealed == set(map(str, control))
