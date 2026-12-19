"""Persistent home, live work and both entry points across a native release."""

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import shlex
import shutil
import threading

from client.connection import Connection, NotRunning, ProtocolError
from dev.installed.proof import (
    CLI, CURRENT, MACHINE, PYTHON, SYSTEM, Profile, eventually, installed_shell, run,
)
from dev.installed.upgrade import NEXT, NOTES, profile_command, seed, verify
from dev.stress.model_server import chunks
from dev.tests.model.fake_server import FakeServer
from installation import install_folder, releases, web_host
from operating_system import door
from paths import Paths


def drive(work, profile, target, action, **fields):
    contract = dict(current=CURRENT, next=NEXT, note=NOTES.splitlines()[-1], **fields)
    # The browser test runner has its own OS PATH. The installed command,
    # Desktop and both listeners have no Node on theirs.
    env = None if action.startswith("web") else profile.env
    output = run(shutil.which("node"), Path(__file__).with_name("updates.cjs"),
                 work / "packager", target, action, json.dumps(contract),
                 env=env, cwd=profile.root, timeout=420)
    if output:
        print(output, flush=True)


def web(work, profile, action, **fields):
    # Hand the installed command's one-use browser launch to Playwright.
    # Neither the sign-in URL nor its pairing data enters a command log.
    python = profile.store.release(profile.store.current_version()) / PYTHON
    handoff = profile.root / "open.py"
    link = profile.root / "launch"
    handoff.write_text(
        'import pathlib, sys\npathlib.Path(__file__).with_name("launch").write_text(sys.argv[1], encoding="utf-8")\n',
        encoding="utf-8",
    )
    browser = f'"{python.as_posix()}" -I -B "{handoff.as_posix()}" %s'
    output = run(profile.command, "web", env=dict(profile.env, BROWSER=browser), cwd=profile.root)
    assert "ZERO's web UI" in output and link.exists()
    try:
        drive(work, profile, link, action, **fields)
    finally:
        link.unlink(missing_ok=True)


class Work:
    """A real model protocol with deterministic waits, jobs and a parked question."""

    def __init__(self):
        self.active = threading.Event()
        self.resume = threading.Event()
        self.queued = threading.Event()
        self.background = threading.Event()
        self.asked = threading.Event()
        self.answered = threading.Event()

    def answer(self, handler, body):
        if not handler.path.endswith("/chat/completions"):
            return False
        text = json.dumps(body["messages"])
        action = None
        if "read the receipt" in text and not any(
                item["role"] == "tool" for item in body["messages"]):
            action = ("read_file", {"path": "receipt.txt"})
        elif "hold this turn" in text and not self.active.is_set():
            self.active.set()
            assert self.resume.wait(90)
        elif "follow-up message" in text:
            self.queued.set()
        elif "start a job" in text and not self.background.is_set():
            command = ("Start-Sleep -Seconds 180" if SYSTEM == "windows"
                       else "exec /bin/sleep 180")
            action = ("run_command", {"command": command, "background": True})
            self.background.set()
        elif "ask me now" in text and not self.asked.is_set():
            action = ("ask_user", {"question": "Retain these changes?"})
            self.asked.set()
        elif "retain the edits" in text:
            self.answered.set()
        reply = dict(content="" if action else "Applied.", calls=[action] if action else [])
        handler.send_response(200)
        handler.send_header("Content-Type", "text/event-stream")
        handler.end_headers()
        for frame in chunks(reply, "small", len(body["messages"])):
            handler.event(frame)
        handler.wfile.write(b"data: [DONE]\n\n")
        return True


def configure(profile, fake, *, with_default=True):
    seed(profile)
    (profile.home / "models.toml").write_text(
        f'[trial]\nurl = "{fake.url}"\ncontext_window = 131072\napi = "chat_completions"\n',
        encoding="utf-8")
    default = 'model = "trial/small"\n' if with_default else ""
    (profile.home / "config.toml").write_text(
        'auto_check_updates = false\nmode = "full"\nnetwork = "on"\n' + default, encoding="utf-8")
    repo = profile.root / "project"
    repo.mkdir()
    if SYSTEM == "windows":
        profile.env["PATH"] += os.pathsep + str(Path(shutil.which("git")).parent)
        assert not shutil.which("node", path=profile.env["PATH"])
    profile.run("git", "-C", repo, "init", "-b", "main")
    profile.run("git", "-C", repo, "-c", "user.name=Trial", "-c", "user.email=t@example.test",
                "commit", "--allow-empty", "-m", "base")
    return repo


def first_turn(client, repo):
    """A pending selection forces the first-turn journal barrier before model I/O."""
    target = repo / "receipt.txt"
    target.write_text("durable first step", encoding="utf-8")
    try:
        sid = client.start("First turn", workspace=str(repo))["session"]
        client.set(sid, search_service="off")
        client.send("read the receipt", session=sid)
        eventually(lambda: not client.hello()["busy_with"], 30)
        history = client.read(sid)
        text = json.dumps(history["records"])
        assert "durable first step" in text and "Applied." in text, text
        assert history["runs_with"]["search_service"] == "off"
        print("Verified first-turn journal sync and tool continuation", flush=True)
    finally:
        target.unlink()


def active_work(profile, client, repo, work, mirror):
    pid = client.hello()["pid"]

    def refused(reason):
        output = profile.run(profile.command, "update", success=False)
        assert "Finish active work" in output and reason in output, output
        assert client.hello()["pid"] == pid and not profile.store.transaction.exists()

    message = client.send("hold this turn", workspace=str(repo))
    sid = message["session"]
    try:
        assert work.active.wait(25), client.read(sid)
        refused("1 turn is running")
        queued = client.send("follow-up message", session=sid, when_busy="queue")
        assert queued["ok"] and not work.queued.is_set()
        refused("1 turn is running")
    finally:
        work.resume.set()
    assert work.queued.wait(30), client.read(sid)
    eventually(lambda: not client.hello()["busy_with"])
    print("Verified active and queued turns survive refused updates", flush=True)

    def only_job():
        status = client.hello()["busy_with"]
        return status.get("jobs") if set(status) == {"jobs"} else None

    # The first refusal below depends on the coordinator's final idle
    # decision. The second checks the server's preflight on an existing job.
    with ThreadPoolExecutor(max_workers=1) as worker:
        with mirror.pause_download(releases.archive_name(NEXT)) as started:
            attempt = worker.submit(profile.run, profile.command, "update", success=False, timeout=240)
            assert started.wait(60), "The installed updater did not request the archive."
            task = client.send("start a job", workspace=str(repo))
            assert work.background.wait(20), client.read(task["session"])
            jobs = eventually(only_job, 20)
    try:
        output = attempt.result()
        assert "Update paused because 1 job is running" in output, output
        assert client.hello()["pid"] == pid and only_job() == jobs
        assert profile.store.current_version() == CURRENT and not profile.store.transaction.exists()
        print("Verified late work blocks takeover after a real download and stage", flush=True)
        refused("1 job is running")
        assert only_job() == jobs
        # An abandoned connection can't interrupt a live job or retire the server.
        with door.connect(Paths(profile.home).socket, 5) as leaving:
            leaving.sendall(b'{"message":"server/hello"')
        assert only_job() == jobs and client.hello()["pid"] == pid
    finally:
        # Never hide a dead listener behind a second failed status request.
        for job in jobs:
            try:
                client.stop_job(job)
            except NotRunning:
                break
    eventually(lambda: not client.hello()["busy_with"], 30)
    assert client.hello()["pid"] == pid
    print("Verified running job survives a refused update and a client disconnect", flush=True)


def parked_work(client, repo, work):
    sid = client.start("Pending question", workspace=str(repo), worktree=True)["session"]
    checkout = client.call({"message": "workspace/checkout", "session": sid})["directory"]
    scratch = Path(checkout) / "uncommitted.txt"
    scratch.write_bytes(b"still here")
    client.send("ask me now", session=sid)
    assert work.asked.wait(30), client.read(sid)
    eventually(lambda: not client.hello()["busy_with"], 30)
    prompt = next(s["ask"] for s in client.sessions() if s["id"] == sid)
    assert prompt["id"] and "Retain these changes?" in prompt["command"]
    return dict(session=sid, checkout=checkout), prompt


def continue_work(profile, fields, prior, work):
    client = Connection(Paths(profile.home))
    sid = fields["session"]
    checkout = client.call({"message": "workspace/checkout", "session": sid})["directory"]
    assert checkout == fields["checkout"] and (Path(checkout) / "uncommitted.txt").read_bytes() == b"still here"
    prompt = next(s["ask"] for s in client.sessions() if s["id"] == sid)
    assert prompt["id"] == prior["id"] and prompt["command"] == prior["command"]
    client.send("retain the edits", session=sid, reply_to=prior["id"])
    assert work.answered.wait(30), client.read(sid)
    eventually(lambda: not client.hello()["busy_with"])
    assert not next(s.get("ask") for s in client.sessions() if s["id"] == sid)
    print("Verified parked ask, resumed turn and uncommitted worktree after the bump", flush=True)


def fingerprint(root):
    """All relative names, file contents and link targets, including the desktop profile."""
    digest = hashlib.sha256()
    for item in sorted(root.rglob("*")):
        name = item.relative_to(root).as_posix().encode()
        if item.is_symlink():
            value = b"link" + os.readlink(item).encode()
        elif item.is_file():
            value = b"file" + bytes.fromhex(install_folder.digest(item))
        else:
            value = b"dir"
        digest.update(name + b"\0" + value + b"\0")
    return digest.hexdigest()


def host(profile):
    row = web_host.WebHost(profile.store, profile.home).active()
    assert row and row["version"] == profile.hello()["version"]
    return row["pid"]


def remove_command(profile):
    before = fingerprint(profile.home)
    profile.run(profile.command, "uninstall")
    eventually(lambda: not profile.command.exists(), 45)
    # Removing an external bundle cannot notify the engine reliably (it
    # might also have moved). Preserve the last Desktop registration.
    assert profile.store.state()["owners"] == {"cli": False, "desktop": True}
    assert profile.store.current_version() == NEXT
    assert fingerprint(profile.home) == before
    print("Verified removal of CLI · complete home SHA-256 unchanged", before, flush=True)


def web_update(work, temp, mirror, shell):
    profile = Profile(temp / "browser", mirror.url)
    mirror.select(CURRENT)
    try:
        profile.install(work / "public")
        assert not profile.home.exists()
        web(work, profile, "web-welcome")
        assert profile.hello()["version"] == CURRENT
        assert not profile.store.state()["owners"]["desktop"]
    finally:
        profile.stop()

    activity = Work()
    with FakeServer(answer_model=activity.answer, windows={"small": 131072}) as fake:
        repo = configure(profile, fake, with_default=False)
        try:
            original = profile.start()
            client = Connection(Paths(profile.home))
            assert client.servers()["readiness"] == "routes_without_default"
            profile.desktop(shell, work / "packager", "connect")
            assert original["pid"] == profile.hello()["pid"]
            chosen = client.servers()
            assert chosen["readiness"] == "ready" and chosen["default"] == "trial/small"
            calls = [body["model"] for path, _, body in fake.seen if path.endswith("/chat/completions")]
            assert calls == ["small"], calls
            first_turn(client, repo)
            listener = host(profile)
            mirror.select(NEXT)
            status = profile.run(profile.command, "update", "--check")
            assert "Engine" in status and "Desktop" in status and NOTES in status, status
            assert profile.store.current_version() == CURRENT
            active_work(profile, client, repo, activity, mirror)
            fields, question = parked_work(client, repo, activity)
            web(work, profile, "web-update", **fields)
            assert profile.hello()["pid"] != original["pid"] and host(profile) != listener
            continue_work(profile, fields, question, activity)
        finally:
            profile.stop()
        verify(profile, NEXT)
        remove_command(profile)
        try:
            profile.desktop(shell, work / "packager", "attach")
            assert profile.hello()["version"] == NEXT
            assert not profile.command.exists() and not profile.store.state()["owners"]["cli"]
            print("Verified older standalone Desktop with upgraded home after command removal", flush=True)
        finally:
            profile.stop()
        verify(profile, NEXT)
    return profile


def alternate(work, profile, original):
    # A different build of this generation, and a CLI from the next one.
    # Neither launcher owns the listener already serving this home.
    alternate = profile.root / "other-build"
    shutil.copytree(work / "engine", alternate)
    with (alternate / "zero/CHANGELOG.md").open("a", encoding="utf-8") as stream:
        stream.write("\nAnother candidate of this release.\n")
    data = install_folder.release_file(alternate)
    data["payload"] = install_folder.content_hash(alternate)
    (alternate / "release.json").write_text(json.dumps(data), encoding="utf-8")
    for engine in (alternate, work / "upgrade/engine"):
        fingerprint = profile.run(engine / PYTHON, "-I", "-B", "-c",
                                  "import sys; sys.path.insert(0, sys.argv[1]); "
                                  "from protocol.version import build_hash; print(build_hash())", engine / "zero")
        assert fingerprint != original["build"]
        status = json.loads(profile.run(engine / "bin" / CLI, "server", "start", "--json"))
        assert status["pid"] == original["pid"]
    shutil.rmtree(alternate)
    print("Verified attachment across build hashes and release numbers", flush=True)


def idle(work, temp, mirror):
    mirror.select(CURRENT)
    profile = Profile(temp / "idle", mirror.url)
    profile.run(work / "engine/bin" / CLI, "install", "--bin", profile.command.parent)
    seed(profile)
    (profile.home / "config.toml").write_text(
        "server_idle_minutes = 0.10\nauto_check_updates = true\n", encoding="utf-8")

    def last_check():
        # Status is scoped to the installed client, just like check and apply.
        return profile_command(profile, """
import sys
sys.path.insert(0, sys.argv[1])
from client.connection import Connection
from paths import Paths
print(Connection(Paths()).updates().get("last_checked_at") or "")
""")

    def checks():
        return sum(route.endswith("/releases/latest") for _, route in mirror.requests())

    initial = checks()
    try:
        server = profile.start()
        try:
            Connection(Paths(profile.home)).updates()
        except ProtocolError as error:
            assert "another installation" in str(error)
        else:
            raise AssertionError("The source checkout claimed an installed server's update store.")
        assert not profile.store.transaction.exists()
        checked = eventually(last_check)
        assert checks() == initial + 1
        # Wait for an actual idle departure, without sending polling traffic.
        eventually(lambda: not profile.store.occupied(CURRENT), 35)
        status = profile.run(profile.command, "server", "status", "--json", success=False)
        assert not json.loads(status)["ok"]
        assert profile.start()["pid"] != server["pid"]
        assert last_check() == checked and checks() == initial + 1
        print("Verified real idle exit and relaunch with one persisted daily check", flush=True)
    finally:
        profile.stop()


def shell_update(work, profile, shell, resources):
    app, kind, image = shell
    if kind == "appimage":
        other = resources[1].parent.parent / "zero-desktop"
        profile.env.pop("APPIMAGE")
        verified_download(work, profile, other, "deb")
        profile.env["APPIMAGE"] = str(image)
    if kind == "dmg":
        verified_download(work, profile, app, "dmg")
        return
    drive(work, profile, app, kind)
    if kind == "appimage":
        candidate = work / "upgrade/public" / f"zero-{NEXT}-{MACHINE}.AppImage"
        assert install_folder.digest(image) == install_folder.digest(candidate)
        shutil.rmtree(app.parent)
        run(image, "--appimage-extract", cwd=app.parent.parent, output=False)
    else:
        assert kind == "nsis"
        def installed():
            try:
                return app.is_file() and install_folder.release_file(resources[0])["version"] == NEXT
            except (install_folder.InstallError, OSError, KeyError, ValueError):
                return False
        eventually(installed, 180)
    # Check the actual installed engine too, including during NSIS extraction.
    def loaded():
        try:
            return install_folder.verify_tree(resources[0], NEXT) == install_folder.release_file(work / "upgrade/engine")
        except (install_folder.InstallError, OSError, ValueError):
            return False
    eventually(loaded, 90)
    drive(work, profile, app, "reopen")
    assert profile.store.state()["shell"]["version"] == NEXT
    print("Verified replacement and reopen of", kind, NEXT, flush=True)


def verified_download(work, profile, app, extension):
    name = f"zero-{NEXT}-{MACHINE}.{extension}"
    target = profile.store.updates / name
    detail = {"path": str(target)}
    if extension == "deb":
        detail["command"] = "sudo apt install " + shlex.quote(str(target))
    drive(work, profile, app, extension, download=detail)
    assert install_folder.digest(target) == install_folder.digest(work / "upgrade/public" / name)
    assert profile.store.state()["shell"]["version"] == CURRENT
    print("Verified assisted", extension, "action and downloaded SHA-256", flush=True)


def desktop_update(work, temp, mirror, shell, resources):
    mirror.select(CURRENT)
    profile = Profile(temp / "standalone", mirror.url)
    try:
        profile.desktop(shell, work / "packager", "install")
        original = profile.hello()
        assert original["pid"] == profile.start()["pid"]
        alternate(work, profile, original)
        assert host(profile) and profile.hello()["pid"] == original["pid"]
    finally:
        profile.stop()

    seed(profile)
    mirror.select(NEXT)
    try:
        old = profile.start()
        drive(work, profile, shell[0], "desktop")
        assert profile.hello()["pid"] != old["pid"] and host(profile)
        assert profile.run(profile.command, "--version") == "zero " + NEXT
        shell_update(work, profile, shell, resources)
    finally:
        profile.stop()
    verify(profile, NEXT)
    return profile


def terminal_update(work, temp, mirror):
    profile = Profile(temp / "terminal", mirror.url)
    profile.run(work / "engine/bin" / CLI, "install", "--bin", profile.command.parent)
    engine = profile.store.release(CURRENT)
    with FakeServer() as fake:
        configure(profile, fake)
        mirror.select(NEXT)
        try:
            print(profile.run(engine / PYTHON, "-I", "-B", "-X", "utf8",
                              Path(__file__).with_name("terminal.py"), engine / "zero",
                              CURRENT, NEXT, NOTES.splitlines()[-1], timeout=420), flush=True)
        finally:
            profile.stop()
    verify(profile, NEXT)
    eventually(lambda: not engine.exists(), 45)


def prove(work, temp, mirror):
    idle(work, temp, mirror)
    terminal_update(work, temp, mirror)
    with installed_shell(work / "public", temp) as (shell, resources):
        if SYSTEM == "linux":
            image = temp / "My ZERO.AppImage"
            shutil.copy2(shell[-1], image)
            shell = (*shell[:2], image)
        browser = web_update(work, temp, mirror, shell)
        standalone = desktop_update(work, temp, mirror, shell, resources)
        first, second = fingerprint(browser.home), fingerprint(standalone.home)
    # NSIS uninstalls when the context closes. Remove the real extracted
    # macOS bundle or the portable executable and its extraction on Linux.
    if SYSTEM == "linux":
        image.unlink()
    if SYSTEM != "windows":
        shutil.rmtree(temp / "shell")
    eventually(lambda: not shell[0].exists(), 45)
    assert not shell[-1].exists()
    assert (first, second) == (fingerprint(browser.home), fingerprint(standalone.home))
    print("Verified Desktop removal in both orders · both complete home hashes unchanged", flush=True)
    assert standalone.command.exists()
    try:
        assert standalone.start()["version"] == NEXT
        assert "newest release" in standalone.run(standalone.command, "update")
    finally:
        standalone.stop()
    verify(standalone, NEXT)
    print("Verified surviving CLI with the bumped home after Desktop removal", flush=True)
    remove_command(standalone)
