"""The native host gets only a signed page and an admitted checkout."""

from pathlib import Path
import re

import pytest

from apps.cli import main as cli
from apps.http_door import desktop, main
from client.connection import Connection, ProtocolError
from helpers import server_process
from test_http_door import door, send


def test_only_styles_receive_a_fresh_nonce(door):
    nonces = []
    for _ in range(2):
        response, body = send(door, "GET", "/")
        header = response.getheader("Content-Security-Policy")
        nonce = re.search(rb'<link nonce="([^"]+)" rel="stylesheet"', body)[1].decode()
        assert "style-src 'self' 'nonce-" + nonce + "';" in header
        assert "script-src 'self';" in header and "unsafe-" not in header
        assert response.getheader("Cache-Control") == "no-store"
        nonces.append(nonce)
    assert nonces[0] != nonces[1]
    static, _ = send(door, "GET", "/ui/app.js")
    assert "nonce-" not in static.getheader("Content-Security-Policy")


def test_desktop_dispatch_and_native_launch_do_not_carry_pairing(paths, tmp_path, monkeypatch):
    started = []
    monkeypatch.setattr(cli, "run_http_door", main.main)
    monkeypatch.setattr(desktop, "start", lambda home, launch: started.append((home, launch)) or 0)
    assert cli.main(["app", "new", "--cd", str(tmp_path), "--mode", "workspace"]) == 0
    (home, launch), = started
    assert home.home == paths.home
    assert launch == {"workspace": str(tmp_path.resolve()), "view": "new", "mode": "workspace"}
    installed = {"runtime": "runtime", "preload": "preload"}
    config = desktop.configuration(paths, launch, installed)
    assert set(config) == {"home", "preload", "bridge", "launch"}
    assert Path(config["bridge"][-1]) == Path(desktop.__file__).resolve()
    with pytest.raises(ValueError, match="Unknown"):
        desktop.handle(paths, {"action": "anything"})


def checkout(paths, sid):
    return Connection(paths).call({"message": "workspace/checkout", "session": sid})["directory"]


def test_pty_checkout_is_resolved_by_the_server(paths, tmp_path):
    with server_process(paths, tmp_path, []):
        folder = tmp_path / "work"
        session = Connection(paths).start("Workbench", workspace=str(folder))["session"]
        assert checkout(paths, session) == str(folder.resolve())
        for missing in ("", "missing"):
            with pytest.raises(ProtocolError):
                checkout(paths, missing)
        with pytest.raises(ValueError, match="Unknown"):
            desktop.handle(paths, {"action": "checkout", "session": session, "directory": str(tmp_path)})


def test_workbench_follows_live_session_access(paths, tmp_path):
    with server_process(paths, tmp_path, []):
        client = Connection(paths)
        project = tmp_path / ".one"
        project.mkdir()
        sid = client.start("Ordinary", workspace=str(project), mode="workspace")["session"]
        assert checkout(paths, sid) == str(project.resolve())
        sid = client.start("Control", workspace=str(paths.home), mode="full")["session"]
        assert checkout(paths, sid) == str(paths.home.resolve())
        client.set(sid, mode="workspace")
        with pytest.raises(ProtocolError, match="private"):
            checkout(paths, sid)
        client.set(sid, mode="full")
        assert checkout(paths, sid) == str(paths.home.resolve())


def test_terminal_refuses_private_and_retired_folders(paths, tmp_path):
    from components.worktrees.checkout import Checkout

    with pytest.raises(ValueError, match="private"):
        Checkout(paths.home, paths)
    with server_process(paths, tmp_path, []):
        import subprocess

        repo = tmp_path / "work"
        for args in (["init", "-b", "main"], ["-c", "user.name=Test", "-c", "user.email=t@example.com",
                                              "commit", "--allow-empty", "-m", "test"]):
            subprocess.run(["git", "-C", str(repo), *args], check=True)
        client = Connection(paths)
        sid = client.start("Managed", workspace=str(repo), worktree=True)["session"]
        folder = checkout(paths, sid)
        assert Path(folder).is_relative_to(paths.worktrees.resolve())
        client.call({"message": "session/cleanup_worktree", "session": sid, "id": "clean"})
        with pytest.raises(ProtocolError, match="cleaned"):
            checkout(paths, sid)


def test_desktop_stamps_a_virgin_home_before_its_profile(tmp_path, monkeypatch):
    from paths import Paths, check_home

    paths = Paths(tmp_path / "first run")
    order = []
    original = Path.mkdir

    def mkdir(folder, *args, **kwargs):
        if folder == paths.home / "desktop":
            order.append(check_home(paths.home))
        return original(folder, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", mkdir)
    reply = desktop.check_home(paths)
    assert order == [True] and Path(reply["profile"]) == paths.home / "desktop"
    assert Path(reply["profile"]).is_dir()
    other = Paths(tmp_path / "unsupported")
    other.home.mkdir()
    (other.home / "state").mkdir()
    with pytest.raises(ValueError, match="format.json"):
        desktop.check_home(other)
    assert not (other.home / "desktop").exists()


def test_startup_signals_each_step_and_never_connects_before_home_admission(tmp_path, monkeypatch):
    from paths import Paths, check_home

    order = []
    paths = Paths(tmp_path / "first run")
    monkeypatch.setattr(desktop, "preparing", order.append)
    monkeypatch.setattr(desktop.launcher, "ensure_door", lambda p: order.append("listener"))
    monkeypatch.setattr(desktop.launcher, "sign_in_url", lambda p: "http://zero.localhost/?sign_in=once")

    def hello(connection):
        assert check_home(paths.home) and (paths.home / "desktop").is_dir()
        order.append("hello")

    monkeypatch.setattr(desktop.launcher.Connection, "hello", hello)
    reply = desktop.startup(paths, {"session": "example"})
    assert reply["url"].endswith("?sign_in=once&session=example")
    assert order == ["profile", "sessions", "hello", "connection", "listener"]
    order.clear()
    other = Paths(tmp_path / "unsupported")
    (other.home / "state").mkdir(parents=True)
    with pytest.raises(ValueError, match="format.json"):
        desktop.startup(other, {})
    assert order == ["profile"]


def test_explicit_open_survives_both_launch_parsers(tmp_path, monkeypatch):
    launches = []
    monkeypatch.setattr(cli, "run_http_door", main.main)
    monkeypatch.setattr(desktop, "start", lambda paths, launch: launches.append(launch) or 0)
    folder = tmp_path / "Ada's [folder]"
    folder.mkdir()
    monkeypatch.chdir(folder)
    assert cli.main(["app"]) == cli.main(["app", "."]) == cli.main(["app", "--cd", str(folder)]) == 0
    assert launches == [{"workspace": str(folder)}, *[{"workspace": str(folder), "view": "folder"}] * 2]
    for args in (["app", "missing"], ["app", ".", "--cd", str(folder)], ["app", ".", "--resume"]):
        with pytest.raises(SystemExit) as stopped:
            cli.main(args)
        assert stopped.value.code == 2


def test_repair_of_a_paired_document_consumes_a_fresh_code_once(door, monkeypatch):
    import json
    from apps.http_door.guard import sign_in_code

    token = "before"
    monkeypatch.setattr(door.guard, "token", lambda **_kw: token)
    former = door.guard.sign_in(sign_in_code(token))
    token = "after"
    fresh = {"sign_in": sign_in_code(token)}
    location = {"Origin": f"http://127.0.0.1:{door.port}"}
    assert send(door, "POST", "/api/browser", fresh)[0].status == 403
    reply, raw = send(door, "POST", "/api/browser", fresh, location)
    assert reply.status == 200 and reply.getheader("Cache-Control") == "no-store"
    cookie = door.guard.restore_browser(json.loads(raw)["key"])
    assert cookie != former.cookie and cookie in reply.getheader("Set-Cookie")
    assert send(door, "POST", "/api/browser", fresh, location)[0].status == 403
