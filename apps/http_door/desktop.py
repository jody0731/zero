"""Launch the desktop host and answer its short-lived requests over private stdio."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from apps.http_door import launcher
from client.connection import NotRunning, ProtocolError
from installation import coordinator, discovery, install_folder, releases
from operating_system import home_lock, installation
from paths import Paths, own_python, prepare_home


DESKTOP = Path(__file__).resolve().parents[1] / "desktop"


def report(text):
    print(text, file=sys.stderr)


def preparing(step):
    # Only this small vocabulary crosses to the offline preparing screen.
    print("ZERO/prepare", step, file=sys.stderr, flush=True)


def handle(paths, request):
    action = request["action"]
    if action == "open":
        return {"url": launcher.open_page(paths, request["launch"], report=report)}
    if action == "recover":
        # Restoring a passive window must not keep the engine running.
        launcher.ensure_door(paths)
        return {"url": launcher.sign_in_url(paths)}
    if action == "update_desktop":
        return discovery.desktop_update(install_folder.installed(), request["version"])
    if action == "install":
        store = install_folder.installed()
        if not store:
            raise ValueError("Install the desktop application to add the zero command.")
        state = store.state()
        if not state["owners"][install_folder.CLI]:
            store.register(store.release(store.current_version()), install_folder.CLI)
        return {"command": store.state()["command"]}
    raise ValueError("Unknown desktop request.")


def runtime():
    node = shutil.which("node")
    if not node:
        raise NotRunning("The desktop workbench needs Node.js 22.12 or later and npm.")
    result = subprocess.run(
        [node, str(DESKTOP.parents[1] / "dev/desktop.cjs")], cwd=DESKTOP,
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, timeout=360, check=True, text=True,
    )
    return json.loads(result.stdout)


def bridge():
    return [*own_python(), str(Path(__file__).resolve())]


def prepare_installation(executable):
    """The Windows installer can populate an empty store without opening a home."""
    source = install_folder.release_folder()
    if (not source or Path(executable).resolve() != source.parent.parent / "ZERO.exe"
            or not Path(executable).is_file()):
        raise ValueError("Expected the installed ZERO desktop executable.")
    store = install_folder.InstallFolder()
    # An upgrade may be part of a coordinated restart. Only the selected
    # engine can decide whether to finish or recover that transaction.
    if any(p.exists() for p in (store.current, store.transaction, store.uninstalling)):
        return
    info = install_folder.release_file(source)
    shell = dict(path=str(Path(executable).resolve()), kind="nsis", version=info["version"],
                 revision=info["shell_revision"], signed=False)
    steps = {
        "copy": "Copying the shared ZERO engine",
        "verify": "Checking the installed files",
        "test": "Testing the command and Python runtime",
        "place": "Installing the verified engine",
        "register": "Registering ZERO Desktop",
    }
    store.desktop_engine(source, shell, None, progress=lambda step: print(steps[step], flush=True))


def register(paths, shell, launch):
    """Use the embedded engine to bootstrap the shared installation.

    The current engine owns home admission. This lets an older Desktop open a
    home whose format advanced independently, even after CLI removal.
    """
    source = install_folder.release_folder()
    if source is None or not Path(shell["path"]).is_absolute():
        raise ValueError("Expected an installed desktop application.")
    if shell["kind"] not in {"appimage", "deb", "nsis", "dmg"}:
        raise ValueError("Unknown desktop distribution.")
    store = install_folder.InstallFolder()
    coordinator.before_launch(store)
    shell["revision"] = install_folder.release_file(source)["shell_revision"]
    engine = store.desktop_engine(source, shell, paths.home, progress=preparing)
    args = [str(engine / installation.interpreter), "-I", "-B", "-X", "utf8",
            str(engine / "zero/apps/http_door/desktop.py"), "--startup"]
    result = subprocess.run(args, input=json.dumps(launch).encode(), stdout=subprocess.PIPE,
                            check=True, timeout=120)
    admission = json.loads(result.stdout)
    # The embedded client follows the store again on every native request.
    # An open Electron window holds no dependency on a retired interpreter.
    admission["bridge"] = [*bridge(), "--current"]
    return admission


def current(paths):
    store = install_folder.InstallFolder()
    coordinator.before_launch(store)
    engine = store.newest(paths.home, version=store.current_version())
    command = [str(engine / installation.interpreter), "-I", "-B", "-X", "utf8",
               str(engine / "zero/apps/http_door/desktop.py")]
    result = subprocess.run(command, stdin=sys.stdin.buffer, stdout=subprocess.PIPE, timeout=900, check=True)
    return json.loads(result.stdout)


def check_home(paths):
    # A profile in a virgin home would make the home look partially installed.
    with home_lock.acquire_start_lock(paths), home_lock.acquire_app_write_lock(paths.home):
        coordinator.ensure_startable(install_folder.installed())
        prepare_home(paths.home)
        profile = paths.home / "desktop"
        if profile.is_symlink():
            raise ValueError("The desktop profile is a symbolic link.")
        profile.mkdir(mode=0o700, exist_ok=True)
    return {"profile": str(profile), "bridge": bridge()}


def startup(paths, launch):
    """The admitted engine can open the first page without two more interpreters."""
    preparing("profile")
    reply = check_home(paths)
    reply["url"] = launcher.open_page(paths, launch, report=report, progress=preparing)
    return reply


def configuration(paths, launch, installed):
    return {"home": str(paths.home), "bridge": bridge(),
            "preload": installed["preload"], "launch": launch}


def start(paths, launch):
    try:
        store = install_folder.installed()
        if store or install_folder.release_folder() is not None:
            shell = (store or install_folder.InstallFolder()).state().get("shell")
            if not shell or not discovery.desktop_executable(shell):
                raise NotRunning("Install or reopen ZERO Desktop to link this command to the app.")
            env = dict(os.environ, ZERO_HOME=str(paths.home), ZERO_DESKTOP_INTENT=json.dumps(launch))
            for name in ("ELECTRON_RUN_AS_NODE", "ELECTRON_NO_ASAR", "NODE_OPTIONS", "NODE_PATH"):
                env.pop(name, None)
            subprocess.Popen([shell["path"]], env=env, stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return 0
        installed = runtime()
        config = configuration(paths, launch, installed)
        env = dict(os.environ, ZERO_DESKTOP_START=json.dumps(config))
        for name in ("ELECTRON_RUN_AS_NODE", "ELECTRON_NO_ASAR", "NODE_OPTIONS", "NODE_PATH"):
            env.pop(name, None)
        return subprocess.run(
            [installed["electron"], str(DESKTOP / "main.js")],
            env=env, cwd=DESKTOP, stdin=subprocess.DEVNULL,
        ).returncode
    except (OSError, NotRunning, ValueError, subprocess.SubprocessError, install_folder.InstallError) as error:
        report(f"Could not open the desktop workbench. {error}")
        return 1


if __name__ == "__main__":
    try:
        if sys.argv[1:2] == ["--prepare-install"] and len(sys.argv) == 3:
            prepare_installation(sys.argv[2])
            sys.exit(0)
        elif sys.argv[1:] == ["--register"]:
            request = json.load(sys.stdin.buffer)
            response = register(Paths(), request["shell"], request["launch"])
        elif sys.argv[1:] == ["--current"]:
            response = current(Paths())
        else:
            install_folder.hold_engine()
            if sys.argv[1:] == ["--startup"]:
                response = startup(Paths(), json.load(sys.stdin.buffer))
            else:
                response = handle(Paths(), json.loads(sys.stdin.buffer.read(65536)))
    except (OSError, NotRunning, ProtocolError, KeyError, ValueError, subprocess.SubprocessError,
            home_lock.HomeLockBusy, releases.ReleaseError,
            install_folder.InstallError, install_folder.Busy) as error:
        if sys.argv[1:2] == ["--prepare-install"]:
            sys.exit(str(error))
        response = {"error": str(error)}
    print(json.dumps(response), flush=True)
