"""ZERO's HTTP door's own entry: the command line execs this file for `zero web`
and `zero http-door`.

    zero web                      the web UI in the browser: the door found
                                  or started, the page opened signed in
    zero http-door serve          the door, here (systemd's service runs it;
                                  --idle-seconds N)
    zero http-door install        systemd holds the door's port from login
    zero http-door uninstall      ...and no longer
    zero http-door status         where it is and whether systemd holds it
"""

import argparse
import os
import sys
import webbrowser
from pathlib import Path

if __name__ == "__main__":
    # Run as a script: ZERO's folder in place of this one
    folder = str(Path(__file__).resolve().parents[2])
    if sys.flags.safe_path:
        sys.path.insert(0, folder)
    else:
        sys.path[0] = folder
    from installation.install_folder import hold_engine
    if sys.argv[1:2] == ["serve"]:
        hold_engine()

from apps.http_door import launcher
from installation import install_folder, web_host
from protocol import version
from operating_system import activation, home_lock, logs
from apps.http_door.door import IDLE_SECONDS, Door
from client.commands import launch_arguments
from client.connection import NotRunning
from paths import Paths, format_file, release_command, write_whole


def write_log(paths, data):
    """A cold door can answer during maintenance and before first-use admission."""
    try:
        with home_lock.acquire_app_write_lock(paths.home, wait_seconds=0):
            if format_file(paths.home).is_file():
                logs.append(paths.logs / "http-door.log", data)
                return
    except (home_lock.HomeLockBusy, OSError):
        pass
    logs.append(home_lock.http_door_log_path(paths.home), data)


def serve(paths, idle_seconds):
    listener = activation.handed_socket()
    store = install_folder.installed()
    if listener is not None and store is not None:
        # A stable socket unit can point at a newer command while a compatible
        # older server still has active work. Keep that server's HTTP client.
        command = launcher.door_command(paths=paths)
        if Path(command[0]) != release_command(store.release(version.release())):
            activation.reenter(listener, [*command, "--idle-seconds", str(idle_seconds)])
    try:
        door = Door(
            paths, paths.http_door_port, listener=listener,
            idle_seconds=idle_seconds,
        )
    except OSError as error:
        print(f"ZERO's HTTP door couldn't listen on 127.0.0.1:"
              f"{paths.http_door_port}: {error}", file=sys.stderr)
        return 1
    how = "inherited socket" if listener is not None else "its own"
    print(f"ZERO's HTTP door on 127.0.0.1:{paths.http_door_port} ({how}); "
          f"leaves after {idle_seconds:g} s idle.", flush=True)
    if store is None:
        door.serve()
    else:
        with door, web_host.WebHost(store, paths.home).serving(version.release(), door.port) as retire:
            door.serve(retire)
    return 0


def web(paths, opener=webbrowser.open, launch=None):
    """The page, opened signed in."""
    report = (lambda text: print(text, file=sys.stderr))
    try:
        link = launcher.open_page(paths, launch, report=report)
    except NotRunning as error:
        print(error, file=sys.stderr)
        return 1
    print(f"ZERO's web UI: {launcher.web_url(paths)}")
    if not opener(link):
        print("No browser opened here: zero web on a machine with one, or "
              "open the address above and sign in from there.",
              file=sys.stderr)
        return 1
    return 0


def status(paths):
    held = activation.held(paths)
    answering = launcher.knock(paths.http_door_port, 0.5) and (
        launcher.answers(paths))
    how = (f"socket activation, {paths.http_door_unit}.socket" if held
           else "on demand")
    now = "answering" if answering else "not running"
    print(f"ZERO's HTTP door: {launcher.url(paths)} ({how}; {now})")
    return 0


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    parser = argparse.ArgumentParser(prog="zero http-door")
    parser.add_argument("action", choices=("serve", "install", "uninstall",
                                           "status", "web", "app", "system-units"))
    parser.add_argument("--idle-seconds", type=float, default=IDLE_SECONDS,
                        help="serve: seconds with nothing to do before it "
                             "leaves")
    parser.add_argument("--output", help="system-units: review folder")
    launch_arguments(parser)
    args = parser.parse_args(argv)
    if args.destination and args.destination != "new":
        if args.action != "app":
            parser.error("a folder argument belongs to zero app")
        if args.cd or args.resume or args.session:
            parser.error("choose a folder or a session to open")
        args.cd = args.destination
    paths = Paths()
    if args.action == "system-units":
        if not args.output:
            parser.error("system-units needs --output FOLDER")
        try:
            lines = activation.export_clean_address(paths, launcher.door_command(), write_whole, args.output)
        except ValueError as error:
            parser.error(str(error))
        for line in lines:
            print(line)
        return 0
    if args.action == "serve":
        if os.environ.pop(launcher.DETACHED, None):
            with logs.capture(lambda data: write_log(paths, data)):
                return serve(paths, args.idle_seconds)
        return serve(paths, args.idle_seconds)
    if args.action in ("web", "app"):
        folder = Path(args.cd).expanduser() if args.cd else Path.cwd()
        if args.action == "app" and args.cd and not folder.is_dir():
            parser.error(f"no such folder: {folder}")
        launch = {"workspace": str(folder.resolve())}
        if args.action == "app" and args.cd and not args.session:
            launch["view"] = "folder"
        for name in ("session", "model", "mode", "network", "thinking_effort"):
            value = getattr(args, name)
            if value:
                launch[name] = value
        if args.resume:
            launch["view"] = "sessions"
        if args.destination == "new":
            launch["view"] = "new"
        if args.action == "app":
            from apps.http_door.desktop import start
            return start(paths, launch)
        return web(paths, launch=launch)
    if args.action == "status":
        return status(paths)
    if args.action == "install":
        ok, line = activation.install(paths, launcher.door_command(), write_whole)
        print(line, file=sys.stdout if ok else sys.stderr)
        return 0 if ok else 1
    ok, line = activation.uninstall(paths)
    print(line)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
