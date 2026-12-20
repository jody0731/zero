"""Native installed-product checks. Every process uses a disposable user profile."""

from contextlib import contextmanager
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time


SRC = Path(__file__).resolve().parents[2]
if __name__ == "__main__":
    sys.path.insert(0, str(SRC))

from dev.releases_stand_in import StandIn
from dev import release_parity
from installation import install_folder, releases, web_host
from operating_system import SYSTEM, home_lock, installation
from protocol import version


MACHINE = releases.machine()
CURRENT = version.release(SRC)
NAME = f"zero-{CURRENT}-{MACHINE}"
PYTHON = installation.interpreter
CLI = installation.command
TIMEOUT = 150


def run(*command, env=None, cwd=None, data=None, timeout=TIMEOUT, success=True, output=True):
    result = subprocess.run(
        list(map(str, command)), env=env, cwd=cwd, timeout=timeout, input=data, check=False,
        stdout=subprocess.PIPE if output else subprocess.DEVNULL, stderr=subprocess.PIPE,
        encoding="utf-8", errors="replace",
    )
    if (result.returncode == 0) != success:
        raise AssertionError(f"{command[0]} returned {result.returncode}.\n"
                             f"{result.stdout or ''}\n{result.stderr}")
    return (result.stdout or "").strip()


def eventually(check, seconds=20):
    deadline = time.monotonic() + seconds
    while not (value := check()):
        if time.monotonic() >= deadline:
            raise AssertionError(f"Timed out waiting for {check.__name__}.")
        time.sleep(0.25)
    return value


def environment(root):
    home = root / "user"
    home.mkdir(mode=0o700, parents=True)
    (root / "run").mkdir(mode=0o700)
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("ZERO_", "ONE_", "NODE_", "PYTHON"))}
    env.update(HOME=str(home), USERPROFILE=str(home), LOCALAPPDATA=str(root / "local"),
               APPDATA=str(root / "roaming"), XDG_DATA_HOME=str(root / "data"),
               XDG_CACHE_HOME=str(root / "cache"), XDG_CONFIG_HOME=str(root / "config"),
               XDG_STATE_HOME=str(root / "state"), XDG_RUNTIME_DIR=str(root / "run"),
               ZERO_HOME=str(root / "instance"), ONE_HOME=str(root / "other"),
               ZERO_CUSTODY_BACKEND="local_file", SHELL="/bin/bash", PYTHONUTF8="1")
    if SYSTEM == "windows":
        env.pop("SHELL", None)
        base = Path(os.environ["SystemRoot"])
        search = [base / "System32", base, base / "System32/WindowsPowerShell/v1.0"]
    else:
        tools = root / "tools"
        tools.mkdir()
        for name in ("bash", "sh", "dirname", "curl", "openssl", "cmp", "cut", "bwrap", "grep",
                     "tar", "gzip", "tr", "sed", "mktemp", "shasum", "sha256sum", "mkdir", "cat",
                     "ls", "rm", "uname", "head", "env", "git", "awk", "id", "file", "which",
                     "ps", "sw_vers", "xcode-select", "sandbox-exec", "diff", "stat", "readlink"):
            if path := shutil.which(name):
                (tools / name).symlink_to(path)
        search = [tools]
    env["PATH"] = os.pathsep.join(map(str, search))
    assert not shutil.which("node", path=env["PATH"])
    return env


# The Windows wheel lock carries the optionalized MCP SDK. Exercise its
# public messages over the installed ZERO-owned Job Object transport.
WINDOWS_STDIO = r"""
import asyncio
from pathlib import Path
import sys
sys.path.insert(0, sys.argv[1])
from mcp import ClientSession
from components.mcp_servers.stdio import Launch, stdio_client
from components.sandbox.sandbox import Unsandboxed

peer = '''
import json, sys
for line in sys.stdin:
    message = json.loads(line)
    if "id" in message:
        reply = ({"protocolVersion": message["params"]["protocolVersion"],
                  "serverInfo": {"name": "fixture", "version": "1"}, "capabilities": {}}
                 if message["method"] == "initialize" else {"tools": []})
        print(json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": reply}), flush=True)
'''

async def check():
    launch = Launch(Unsandboxed(Path.cwd()), sys.executable, ("-I", "-B", "-c", peer), {}, None)
    async with stdio_client(launch, sys.stderr) as streams, ClientSession(*streams) as session:
        assert (await session.initialize()).server_info.name == "fixture"
        assert (await session.list_tools()).tools == []

asyncio.run(check())
"""


def check_windows_runtime(engine, root):
    """Read the installed runtime using a confined process independent of that interpreter."""
    from operating_system.contracts import MountPlan, SpawnSpec
    from operating_system.windows.sandbox import Process

    workspace = root / "worker"
    workspace.mkdir()
    runtime = engine / PYTHON.parent
    check = """
from pathlib import Path
import sys
base = Path(sys.argv[1])
for name in ("python.exe", "python314t.dll", "vcruntime140.dll", "Lib/encodings/__init__.py"):
    file = base / name
    with file.open("rb") as stream:
        print(name, file.stat().st_size, stream.read(1))
"""
    plan = MountPlan(workspace, workspace, (workspace,), (), (), (), "on")
    env = [(key, os.environ[key]) for key in ("SystemRoot", "WINDIR", "ComSpec", "PATHEXT") if key in os.environ]
    env.extend([("PATH", str(Path(os.environ["SystemRoot"]) / "System32")),
                ("TMP", str(workspace)), ("TEMP", str(workspace))])
    errors = []
    for label, python in (("driver", sys.executable), ("installed", runtime / "python.exe")):
        proc = Process(SpawnSpec((str(python), "-I", "-B", "-c", check, str(runtime)), plan, tuple(env),
                                 subprocess.DEVNULL, subprocess.PIPE, subprocess.PIPE))
        out, err = proc.communicate(timeout=15)
        print(label, hex(proc.returncode), out, err, flush=True)
        if proc.returncode:
            errors.append(label)
    assert not errors, errors


class Profile:
    def __init__(self, root, mirror):
        self.root = root.resolve()
        self.env = environment(self.root)
        self.env[releases.MIRROR_ENV] = mirror
        self.home = Path(self.env["ZERO_HOME"])
        user = Path(self.env["HOME"])
        self.store = install_folder.InstallFolder({
            "linux": root / "data/zero",
            "windows": root / "local/Zero",
            "macos": user / "Library/Application Support/zero",
        }[SYSTEM])
        self.command = (self.store.path / "bin" if SYSTEM == "windows" else user / ".local/bin") / CLI
        self.dispatcher = self.store.path / "launcher" / CLI

    def run(self, *args, **options):
        return run(*args, env=self.env, cwd=self.root, **options)

    def install(self, public):
        assert not self.home.exists()
        if SYSTEM == "windows":
            self.run("powershell.exe", "-NoProfile", "-NonInteractive", "-File", public / "install.ps1",
                     "-Bin", self.command.parent)
        else:
            self.run("/bin/sh", public / "install.sh")
        assert self.store.state()["owners"] == {"cli": True, "desktop": False}
        assert not self.home.exists()
        assert self.run(self.command, "--version") == f"zero {CURRENT}"
        assert "usage: zero" in self.run(self.command, "--help")
        print("Verified fresh signed command install without Node", flush=True)

    def stdio(self):
        calls = [
            {"id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25",
             "clientInfo": {"name": "Installed proof", "version": "1"}, "capabilities": {}}},
            {"method": "notifications/initialized"},
            {"id": 2, "method": "tools/list"},
        ]
        wire = "".join(json.dumps({"jsonrpc": "2.0", **event}) + "\n" for event in calls)
        data = self.run(self.command, "mcp", "serve", data=wire)
        handshake, listing = [json.loads(line) for line in data.splitlines()]
        assert handshake["result"]["serverInfo"]["name"] == "zero"
        names = sorted(tool["name"] for tool in listing["result"]["tools"])
        engine = self.store.release(self.store.current_version())
        if names != ["agents", "board", "message", "start_agent", "wait"]:
            profile = self.run(engine / PYTHON, "-I", "-B", "-X", "utf8", "-c",
                               "import sys; sys.path.insert(0, sys.argv[1]); "
                               "from operating_system import probe; print(probe())", engine / "zero")
            raise AssertionError((names, profile))
        if SYSTEM == "windows":
            self.run(engine / PYTHON, "-I", "-B", "-X", "utf8", "-c", WINDOWS_STDIO, engine / "zero")
        print("Verified installed stdio · five tools", flush=True)

    def removed(self):
        eventually(lambda: not self.command.exists() and not self.store.release(CURRENT).exists())
        eventually(lambda: not any(self.store.path.rglob(".zero-removed-*")))
        assert not self.store.current.exists()
        assert (self.home / "format.json").is_file()

    def hello(self):
        return json.loads(self.run(self.dispatcher, "server", "status", "--json"))

    def status(self):
        for options in ((), ("--json",)):
            times = []
            for _ in range(5):
                begin = time.monotonic()
                response = self.run(self.command, "status", *options)
                times.append(round(1000 * (time.monotonic() - begin), 1))
                if options:
                    report = json.loads(response)
                    assert not report["verified"]
                    assert [row["id"] for row in report["core"]] == ["reasoning", "shell"]
                    assert report["core"][1]["state"] == "live", report
                else:
                    assert response.startswith("CORE\n") and "EXTENSIONS\n" in response
                    assert "System Health [shell]" in response and "zero status --open" in response
            print("Installed status", *options, "ms including process launch", times, flush=True)

    def start(self):
        started = time.monotonic()
        status = json.loads(self.run(self.dispatcher, "server", "start", "--json"))
        print(f"Installed server responded in {time.monotonic() - started:.2f}s", flush=True)
        hello = self.hello()
        assert hello["pid"] == status["pid"] and not hello["development"]
        assert set(version.REQUIRED_FEATURES).issubset(hello["features"])
        return hello

    def desktop(self, shell, modules, action="observe"):
        app, kind, original = shell
        if kind == "appimage":
            self.env["APPIMAGE"] = str(original)
        result = run(shutil.which("node"), SRC / "dev/installed/desktop.cjs",
                     modules, app, self.command, action, timeout=180, cwd=self.root,
                     env=self.env)
        print(result, flush=True)
        assert self.store.state()["owners"]["desktop"]
        assert self.store.state()["shell"]["kind"] == kind
        assert web_host.WebHost(self.store, self.home).active()["version"] == self.hello()["version"]
        assert (self.home / "format.json").is_file()

    def stop(self):
        if self.dispatcher.exists():
            self.run(self.dispatcher, "server", "stop")
        with home_lock.acquire_door_start_lock(self):
            web_host.WebHost(self.store, self.home).retire()
        if self.store.current.exists():
            eventually(lambda: not self.store.occupied(self.store.current_version()))


@contextmanager
def installed_shell(public, temp, *, setup=None):
    """Extract from the actual delivery format, including NSIS's install step."""
    target = temp / "shell"
    target.mkdir()
    if SYSTEM == "linux":
        image = public / (NAME + ".AppImage")
        image.chmod(0o755)
        run(image, "--appimage-extract", cwd=target, output=False)
        app = target / "squashfs-root/zero-desktop"
        deb = target / "deb"
        run("dpkg-deb", "-x", public / (NAME + ".deb"), deb)
        second, = deb.glob("opt/*/resources/engine")
        yield (app, "appimage", image), [app.parent / "resources/engine", second]
    elif SYSTEM == "macos":
        mount = target / "mount"
        run("hdiutil", "attach", public / (NAME + ".dmg"), "-readonly", "-nobrowse", "-mountpoint", mount)
        try:
            run("ditto", mount / "ZERO.app", target / "ZERO.app")
        finally:
            run("hdiutil", "detach", mount)
        app = target / "ZERO.app/Contents/MacOS/ZERO"
        yield (app, "dmg", app), [app.parent.parent / "Resources/engine"]
    else:
        if not os.environ.get("GITHUB_ACTIONS"):
            raise RuntimeError("NSIS proofs need a disposable Windows CI user.")
        profile = setup or Profile(temp / "wizard", "")
        started = time.monotonic()
        profile.run(public / (NAME + ".exe"), "/S", "/D=" + str(target), timeout=300)
        app = target / "ZERO.exe"
        try:
            print(f"Installed NSIS shell and engine in {time.monotonic() - started:.3f}s", flush=True)
            assert not profile.home.exists() and not profile.command.exists()
            assert profile.store.state()["owners"] == {"cli": False, "desktop": True}
            assert profile.store.current_version() == CURRENT
            assert Path(profile.store.state()["shell"]["path"]) == app
            yield (app, "nsis", app), [target / "resources/engine"]
        finally:
            run(target / "Uninstall ZERO.exe", "/S", "_?=" + str(target))


def verify(work, public, resources):
    descriptor = install_folder.release_file(work / "engine")
    publisher = descriptor["public_key"]
    for engine in resources:
        assert install_folder.verify_tree(engine, CURRENT, publisher) == descriptor
    expected = {p.as_posix(): release_parity.blob((SRC / p).read_bytes(), False, "sha1")
                for p in version.engine_files(SRC)}
    # The installed proof above already performed native package extraction.
    _, signed, packages = release_parity.verify_inventory(public, SRC, expected, "sha1", CURRENT, MACHINE, publisher)
    assert signed == descriptor
    assert len(resources) == len([name for name in packages if not name.endswith(".zip")])
    for name, checksum in packages.items():
        if name.endswith(".zip"):
            release_parity.verify_desktop(public / name, checksum, descriptor)
    print("Verified command, Desktop and committed engine parity", len(expected), "files", flush=True)


@contextmanager
def scratch(work):
    if SYSTEM == "windows":
        # Git creates read-only objects. NSIS can create read-only Start
        # Menu directories. TemporaryDirectory resets both and retries.
        with tempfile.TemporaryDirectory(dir=work, prefix="") as folder:
            yield Path(folder)
        return
    # A fixed location lets the Linux runner load an exact executable profile.
    temp = work / "trial"
    temp.mkdir(mode=0o700)
    try:
        yield temp
    finally:
        shutil.rmtree(temp)


def registered_on_path(folder):
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as registry:
        try:
            value, _ = winreg.QueryValueEx(registry, "Path")
        except FileNotFoundError:
            return False
        return folder in [Path(winreg.ExpandEnvironmentStrings(entry)) for entry in value.split(";")]


def command_only(work):
    """Exercise the embedded Python and the real restricted-token loader before packaging."""
    with scratch(work) as temp:
        profile = Profile(temp / "cli profile", "http://127.0.0.1:1")
        if SYSTEM == "windows" and not os.environ.get("GITHUB_ACTIONS"):
            raise RuntimeError("PATH registration proofs need a disposable Windows CI user.")
        if SYSTEM == "windows":
            assert not registered_on_path(profile.command.parent)
        profile.run(work / "engine/bin" / CLI, "install")
        if SYSTEM == "windows":
            assert registered_on_path(profile.command.parent)
            print("Verified command registration on the user PATH", flush=True)
        try:
            if SYSTEM == "windows":
                check_windows_runtime(profile.store.release(CURRENT), temp)
            profile.stdio()
            assert profile.start()["version"] == CURRENT
        finally:
            profile.stop()
        profile.run(profile.command, "uninstall")
        profile.removed()
        if SYSTEM == "windows":
            assert not registered_on_path(profile.command.parent)
        print("Verified installed command and server before Desktop packaging", flush=True)


def smoke(work):
    public = work / "public"
    with scratch(work) as temp:
        pages = temp / "mirror"
        shutil.copytree(public, pages / ("v" + CURRENT))
        setup = Profile(temp / "wizard", "") if SYSTEM == "windows" else None
        with StandIn(pages) as mirror, installed_shell(public, temp, setup=setup) as (shell, resources):
            verify(work, public, resources)
            if setup:
                # Measure the assisted path as well as the independent cold
                # registration below. Both must open a truly virgin home.
                setup.env[releases.MIRROR_ENV] = mirror.url
                before = setup.store.current.stat().st_mtime_ns
                try:
                    setup.desktop(shell, work / "packager", "prepared")
                    assert setup.store.current.stat().st_mtime_ns == before
                finally:
                    setup.stop()
            profile = Profile(temp / "cli profile", mirror.url)
            try:
                profile.install(public)
                profile.stdio()
                started = profile.start()
                assert started["version"] == CURRENT
                profile.status()
                assert profile.hello()["pid"] == started["pid"]
                profile.run(profile.command, "uninstall", success=False)
                assert profile.store.state()["owners"]["cli"]
                profile.stop()
                assert json.loads(profile.run(profile.command, "status", "--json"))["ok"]
                assert profile.hello()["version"] == CURRENT
            finally:
                profile.stop()
            profile.run(profile.command, "uninstall")
            profile.removed()
            desk = Profile(temp / "desktop profile", mirror.url)
            try:
                assert not desk.home.exists() and not desk.store.current.exists()
                desk.desktop(shell, work / "packager", "install")
                assert desk.store.state()["owners"] == {"cli": True, "desktop": True}
                assert desk.command.is_file() and not desk.command.is_symlink()
                if SYSTEM == "windows":
                    assert registered_on_path(desk.command.parent)
                assert desk.run(desk.command, "--version") == f"zero {CURRENT}"
                assert desk.hello()["pid"] == desk.start()["pid"]
                # Run the documented sequence while the Desktop listener
                # still holds its lease, before any fixture cleanup.
                listener = web_host.WebHost(desk.store, desk.home)
                assert listener.active()
                desk.run(desk.command, "server", "stop")
                desk.run(desk.command, "uninstall")
                eventually(lambda: not desk.command.exists())
                assert not listener.active()
                assert desk.store.state()["owners"] == {"cli": False, "desktop": True}
                assert (desk.home / "format.json").is_file()
            finally:
                desk.stop()
            install_folder.verify_tree(desk.store.release(CURRENT), CURRENT,
                                       install_folder.release_file(work / "engine")["public_key"])
            print("Verified virgin Desktop, shared server, listener retirement and independent command removal",
                  flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work", type=Path, required=True)
    parser.add_argument("--command-only", action="store_true")
    options = parser.parse_args()
    (command_only if options.command_only else smoke)(options.work.resolve())
