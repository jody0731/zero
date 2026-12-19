"""ZERO's command line: the browser, terminal and plain commands,
`zero mcp serve` and the server, each an entry of its own.

Usage:
    zero                     open this folder's latest session in the browser,
                             or a new session on your first visit
    zero tui                 open the terminal app
    zero new                 a new session, this folder its workspace
    zero -r                  open the session list
    zero -p TEXT [--json | --events] [--session ID] [--cd DIR] ...
                             zero session send: send, wait until the session
                             settles, print the answer (--json: one result
                             object; --events: every event, as JSON lines)
    zero agent start MESSAGE   start an agent in this folder
    zero workscheme list       see the available Python workschemes
    zero session|project|agent|workscheme|job|grant|model|setting|mcp ...
                             the plain commands, one for each of the
                             protocol's messages (commands.py)
    zero status [--verify] [--json]  capabilities and active sources
    zero status --open ROW   jump to a capability in terminal settings
    zero server status         whether the server runs, and what keeps it busy
                             (zero server hello the same; --json its reply)
    zero server start [--json] start it if none runs, and print the way in
                             for an app in any language (its socket, token
                             file, protocol, release)
    zero server stop [--force] stop it (asked first if busy)
    zero server [--model NAME] run the server in this terminal
    zero mcp serve           ZERO as an MCP server on stdio, for other agents
    zero mcp list|get|add|remove
                             the MCP servers whose tools ZERO uses
    zero app                 the desktop workbench with an integrated terminal
    zero web                 the web UI in your browser, signed in
    zero http-door serve|install|uninstall|status
                             browser access on loopback, optionally socket-activated
    zero install [--bin DIR] [--dir DIR]
                             register this engine and install its command
                             in the per-user PATH
    zero uninstall           remove the command, and an install's releases
    zero update --check      check engine and Desktop versions and preview changes
    zero update              update the installed engine and home together
    zero update --home PATH  update a stopped home in place
    zero doctor --verify --home PATH  check a home offline
    zero --version           this copy of ZERO's version

Terminal app. Inside, Enter sends (a steer while a turn runs), Shift+Enter
starts a new line, Ctrl+J or Alt+Enter queues a follow-up, Tab (or Ctrl+O) goes
to the sessions and back, Shift+Tab steps the mode (/mode, /network, /model and /cd
change a session from its next turn), Alt+Down goes to the next session that
waits for you or has news, PgUp and PgDn scroll, Ctrl+C stops the turn and
gives back what it hadn't taken, Ctrl+D leaves; / lists the slash commands,
/help the keys. An ask is a box in place of the input: answer it in your own
words.

Every turn runs in the server, and every command reaches it through its socket.
A command starts the server when none answers: a transient systemd user unit,
zero-server, or a detached process where there is no systemd. Nothing of ZERO's
runs from login (systemd only holds the HTTP door's port, zero-http-door.socket,
and starts the door at the first knock), and the server and the door each leave
after their idle minutes with nothing to do. A session's workspace is a folder
on the host.
Background jobs outlive their turn and the terminal; their session is told.

Modes: each a sandbox and who answers asks, least to most permissive, as the
server names them (/mode lists all three, Shift+Tab cycles readOnly and
workspace). --network off or on selects network access separately
from --mode. An interactive command in workspace mode may ask to run
outside the sandbox, and a turn past its step limit asks to go on. A plan (propose_plan)
goes to the same approver; what an ask's "don't ask again" grants is listed by
/permissions. --model chooses the model; without it a new session takes
config.toml's (your default model).

Files: ~/.zero/ ($ZERO_HOME moves it) holds everything ZERO keeps. At its top:
SOUL.md and ZERO.md (who ZERO is; the user's instructions, written on first
use), config.toml (what /settings sets: the theme, new sessions' mode and
models, the limits, the idle time), custody/ (connection credentials),
models.toml (the model servers you added) and permissions.toml (what you saved
from an ask). ~/.zero/state/ holds state.sqlite, sessions/, locks/, jobs/ (each
job's output). Detached logs include ~/.zero/logs/server.log. The app-token
file in the home identifies this user where the local transport needs it.
The local door uses a Unix socket (usually ~/.zero/run/zero.sock) or a Windows
named pipe. Linux locks the home’s parent directory. The per-home native lock
files on macOS and Windows have names ending in server.lock and start.lock.
The installed command (~/.local/bin/zero on Linux and macOS, zero.exe in
%LOCALAPPDATA%\\Zero\\bin on Windows) and Desktop share a per-user engine store
selected by current.json. Removing the command preserves the home."""

import os
import sys


if __name__ == "__main__" and sys.argv[1:] in (["status"], ["status", "--json"]):
    # Ask the running engine before importing the parser and installer.
    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.realpath(__file__))))
    sys.path.insert(0, root)
    from apps.cli.status import passive
    if passive(root):
        sys.exit(0)
    del sys.path[0]

import subprocess
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
MCP_SCRIPT = ROOT / "apps" / "mcp" / "main.py"


def run_mcp():
    """Dispatch before loading CLI commands, startup checks or any service."""
    enter([*python_command(), str(MCP_SCRIPT)])


if __name__ == "__main__":
    if sys.argv[1:] == ["workscheme-host"]:
        # Enter the stdlib-only canvas before importing clients, config or services.
        import runpy
        host = Path(__file__).resolve().parents[2] / "components" / "workschemes" / "host.py"
        runpy.run_path(str(host), run_name="__main__")
        sys.exit(0)
    # Run as a script (the zero on the PATH): ZERO's folder in place of this
    # one, whose names (config, main) would hide ZERO's own
    folder = str(ROOT)
    # With -I (ZERO's own Pythons), which leaves this one out, before
    # the rest
    if sys.flags.safe_path:
        sys.path.insert(0, folder)
    else:
        sys.path[0] = folder

from operating_system import enter, python_command


if __name__ == "__main__" and (ROOT.parent / "release.json").is_file():
    from installation import coordinator
    from installation.install_folder import Busy, InstallError, hold_engine, installed
    try:
        hold_engine()
        store = installed()
        if store and store.transaction.exists():
            coordinator.before_launch(store)
            selected = store.current_version()
            if selected != ROOT.parent.name:
                from paths import release_command
                sys.exit(subprocess.call([str(release_command(store.release(selected))), *sys.argv[1:]]))
    except (Busy, InstallError, OSError) as error:
        sys.exit(str(error))


if __name__ == "__main__" and sys.argv[1:] == ["mcp", "serve"]:
    run_mcp()

import argparse
import json
import shutil
import signal
import textwrap
import time
from datetime import datetime

from operating_system import process_identity, services
from apps.cli import (
    commands, door_units, update,
)
from installation.install_folder import Busy, CLI, InstallError, InstallFolder, default_bin, store_for
# The readers live with the commands; tests and the evals reach them here
from apps.cli.commands import (
    ending, match_session, history_text, list_sessions, print_turn, read_session, show,
)
from client import launcher
from client.connection import (
    Connection, NoAnswer, NotRunning, ProtocolError,
)
from client.launcher import (
    Hung, busy_text, ensure_server, hello, server_pid,
)
from paths import (
    Paths, changelog_version, own_python,
    release_folder, write_whole,
)

NAME = "ZERO"


def install(folder=None, install_dir=None):
    release = release_folder(ROOT)
    if release is None:
        print("This checkout is for development. Install the standalone archive.", file=sys.stderr)
        return 1
    return install_release(release, folder, install_dir)


def install_release(release, folder=None, install_dir=None):
    target = InstallFolder(install_dir) if install_dir else store_for(release) or InstallFolder()
    from installation import coordinator
    try:
        coordinator.before_launch(target)
        placed = target.register(release, CLI, bin_folder=folder)
        command = Path(target.state()["command"])
    except (Busy, InstallError, OSError) as error:
        print(f"ZERO wasn't installed: {error}", file=sys.stderr)
        return 1
    print(f"Installed ZERO {placed.name}. Command: {command}")
    if str(command.parent) not in os.get_exec_path():
        print(f"Add {command.parent} to PATH." if folder else "Open a new terminal to use zero.")
    sys.stdout.flush()
    door_units.keep("install", command)
    return 0


def uninstall():
    from installation.web_host import WebHost
    from operating_system import home_lock

    target = store_for(release_folder(ROOT))
    if target is None:
        print("Run zero uninstall from the installed command.", file=sys.stderr)
        return 1
    paths = Paths()
    host = WebHost(target, paths.home)

    def retire_listener():
        if host.active():
            if hello(paths) is not None:
                raise Busy("ZERO's server is still running. Close clients and run zero server stop first.")
            host.retire()

    try:
        # Use the update coordinator's lock order. Neither launcher can
        # replace the retiring listener or start new work during removal.
        with home_lock.acquire_start_lock(paths), home_lock.acquire_door_start_lock(paths):
            target.uninstall(lambda: door_units.keep("uninstall"), retire_listener=retire_listener)
    except (Busy, InstallError, OSError, ValueError, NoAnswer, ProtocolError, home_lock.HomeLockBusy) as error:
        print(str(error), file=sys.stderr)
        return 1
    print(f"Removed ZERO's command. ZERO's home stays in {paths.home}.")
    return 0


def server_status(paths, as_json=False):
    """`zero server hello` (and `status`): whether the server runs, never
    starting one; `as_json`, its hello as one object."""
    try:
        reply = hello(paths)
    except NoAnswer:
        reply = None
        said = (f"ZERO's server (pid {server_pid(paths)}) doesn't answer; stop it "
                "with: zero server stop --force")
    else:
        said = "ZERO's server isn't running."
    if reply is None:
        print(json.dumps({"ok": False, "error": said}) if as_json else said)
        return 1
    if as_json:
        print(json.dumps(reply, ensure_ascii=False))
        return 0
    started = datetime.fromtimestamp(reply["started_at"]).astimezone()
    print(f"ZERO's server is running (pid {reply['pid']}, since {started:%H:%M}, "
          f"build {reply['build']}): {busy_text(reply['busy_with'])}.")
    return 0


def server_start(paths, connection, as_json=False):
    """`zero server start`: the server started when none answers, as any
    command starts it, then the way in for an app in any language: its
    socket, the token file where the socket can't tell who connects, the
    protocol and the release (`as_json`: one object)."""
    reply = connection.hello()
    way_in = {
        "ok": True, "socket": str(paths.socket),
        "token_file": str(paths.app_token),
        "protocol": reply["protocol"], "version": reply.get("version"),
        "pid": reply["pid"],
    }
    if as_json:
        print(json.dumps(way_in, ensure_ascii=False))
        return 0
    print(f"ZERO's server is running (pid {reply['pid']}, release "
          f"{reply.get('version') or '?'}, protocol {reply['protocol']}).\n"
          f"Its socket: {paths.socket}\nIts token file: {paths.app_token}")
    return 0


def server_stop(paths, force=False, confirm=None, seconds=20, as_json=False):
    """Stop the server cleanly, asking first while anything runs. `force`: for a
    server that doesn't answer, SIGTERM and then SIGKILL. `as_json`: one
    server/stop, its reply printed, nothing asked."""
    if force:
        return kill_server(paths)
    if as_json:
        try:
            reply = launcher.shutdown(paths)
        except NoAnswer:
            reply = {"ok": False, "error": (
                f"ZERO's server (pid {server_pid(paths)}) doesn't answer; stop "
                "it with: zero server stop --force")}
        except NotRunning:
            reply = {"ok": False, "error": "ZERO's server isn't running."}
        print(json.dumps(reply, ensure_ascii=False))
        return 0 if reply.get("stopping") else 1
    try:
        reply = launcher.shutdown(paths)
    except NoAnswer:
        print(f"ZERO's server (pid {server_pid(paths)}) doesn't answer; stop it with: "
              "zero server stop --force")
        return 1
    except NotRunning:
        print("ZERO's server isn't running.")
        return 0
    if not reply.get("ok"):
        raise ProtocolError(reply.get("error", "shutdown refused"))
    cut = not reply["stopping"]
    if cut:
        confirm = confirm or ask_yes
        if not confirm(f"{busy_text(reply['busy_with'])}: stop them? [y/N] "):
            print("Left running.")
            return 1
        launcher.shutdown(paths, force=True)
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            if hello(paths, timeout=0.5) is None:
                print("Stopped ZERO's server." + (
                    " What it cut off resumes at the next start." if cut else ""
                ))
                return 0
        except NoAnswer:
            pass
        time.sleep(0.1)
    print("ZERO's server is still stopping; if it hangs: zero server stop --force")
    return 1


def ask_yes(question):
    if not sys.stdin.isatty():
        return False
    try:
        return input(question).strip().lower() in ("y", "yes")
    except EOFError:
        return False


FORCE_KILL_WAIT_SECONDS = 5


def kill_server(paths, grace=10):
    """Stop a kernel-verified server and confirm its process has exited."""
    resolution = process_identity.resolve_live_server_target(paths)
    if resolution.status == "not_running":
        print("ZERO's server isn't running.")
        return 0
    if resolution.status == "ambiguous":
        print(f"Could not verify ZERO's server: {resolution.detail}", file=sys.stderr)
        return 1

    target = resolution.target
    try:
        try:
            target.send_signal(signal.SIGTERM)
        except ProcessLookupError:
            pass
        if target.wait_exited(grace):
            print(f"Stopped ZERO's server (pid {target.pid}).")
            return 0
        try:
            from operating_system import force_stop
            force_stop(target)
        except ProcessLookupError:
            pass
        if not target.wait_exited(FORCE_KILL_WAIT_SECONDS):
            print(f"Could not confirm ZERO's server (pid {target.pid}) exited.", file=sys.stderr)
            return 1
        print(f"Killed ZERO's server (pid {target.pid}); what it cut off resumes at the next "
              "start.")
        return 0
    except OSError as error:
        print(f"Could not stop ZERO's server (pid {target.pid}): {error}", file=sys.stderr)
        return 1
    finally:
        target.close()


def run_server(model=None):
    """The server in this terminal: server/main.py in this process's place, so
    this command never loads the server's code."""
    argv = [*own_python(), str(launcher.SERVER_SCRIPT)]
    argv += ["--model", model] if model else []
    if (services.needs_supervisor
            and not os.environ.get(process_identity.UNIT_ENV)
            and not os.environ.get(process_identity.SUBREAPER_ENV)):
        argv = [*own_python(), str(launcher.SERVER_SCRIPT), "--subreaper", *argv]
    enter(argv)


# The other apps' own entries, each run in this process's place: the
# command line imports none of them, nor they it
TUI_SCRIPT = ROOT / "apps" / "tui" / "main.py"
HTTP_DOOR_SCRIPT = ROOT / "apps" / "http_door" / "main.py"
# `zero doctor`'s, which loads the harness to try what ZERO needs
DOCTOR_SCRIPT = ROOT / "doctor.py"


def run_tui(argv):
    """`zero`, `zero new`, `zero -r`: the full screen, given the words as
    they came."""
    enter([*own_python(), str(TUI_SCRIPT), *argv])


def run_http_door(argv):
    """`zero web` and `zero http-door …`: the HTTP door's own entry."""
    enter([*own_python(), str(HTTP_DOOR_SCRIPT), *argv])


def run_doctor(*, as_json=False):
    """`zero doctor`: what ZERO needs from the machine, tried."""
    enter([*own_python(), str(DOCTOR_SCRIPT), *(["--json"] if as_json else [])])


COMMANDS = ("zero", "zero new", "zero -r", "zero -p TEXT", "zero session …",
            "zero project …", "zero agent …", "zero workscheme …", "zero attachment …",
            "zero transcribe PATH", "zero speak …",
            "zero job …", "zero grant …", "zero model …",
            "zero setting …", "zero server hello|stop|status|run",
            "zero connect", "zero mcp serve|list|get|add|remove", "zero app", "zero web", "zero tui",
            "zero http-door serve|install|uninstall|status",
            "zero install|uninstall", "zero update", "zero doctor", "zero status", "zero completions SHELL")
OWN_COMMANDS = ("connect", "server", "mcp", "install", "uninstall", "update", "doctor",
                "app", "web", "http-door", "status", "completions")
# The full screen's word; its flags are its own (apps/tui/main.py)
TUI_COMMANDS = ("new", "tui")


def own_parser(name):
    parser = argparse.ArgumentParser(prog=f"zero {name}")
    if name in ("update", "doctor"):
        location = parser.add_mutually_exclusive_group() if name == "update" else parser
        location.add_argument("--home", type=Path, help="path to a stopped ZERO home")
        if name == "update":
            location.add_argument("--check", action="store_true", help="show versions and release notes")
        if name == "doctor":
            group = parser.add_mutually_exclusive_group()
            group.add_argument("--verify", action="store_true", help="check the home offline")
            group.add_argument("--json", action="store_true", help="print the shareable diagnostics bundle")
    elif name == "status":
        parser.add_argument("--verify", action="store_true", help="check endpoints without running inference")
        parser.add_argument("--session", help="use this session’s model and sources")
        output = parser.add_mutually_exclusive_group()
        output.add_argument("--json", action="store_true", help="print the structured capability report")
        output.add_argument("--open", metavar="ROW", help="open this row in terminal settings")
    elif name == "server":
        parser.add_argument("action", nargs="?", default="run",
                            choices=("run", "hello", "status", "start",
                                     "stop"))
        parser.add_argument("--model", help="run: new sessions' default model")
        parser.add_argument(
            "--force", action="store_true",
            help="stop: SIGTERM, then SIGKILL, for a server that hangs",
        )
        parser.add_argument("--json", action="store_true",
                            help="hello, status, start, stop: the reply "
                                 "as one JSON object")
    elif name == "completions":
        from apps.cli.completions import SHELLS
        parser.add_argument("shell", choices=SHELLS)
    elif name == "connect":
        from apps.cli.connect import TARGETS
        parser.add_argument("target", nargs="?", choices=TARGETS)
    elif name == "mcp":
        # list, get, add and remove are the family's (commands.py)
        parser.add_argument("action", choices=("serve",),
                            help="serve: ZERO as an MCP server on stdio")
    elif name == "http-door":
        parser.add_argument("action", choices=(
            "serve", "install", "uninstall", "status", "system-units"),
            help="serve: the door here; install: systemd holds its port; "
                 "status: where the browser connects")
        parser.add_argument("--output")
        parser.add_argument("--idle-seconds", type=float,
                            help="serve: seconds idle before it leaves")
    elif name in ("web", "app"):
        from client.commands import launch_arguments
        launch_arguments(parser, mode_help=commands.MODES_HELP)
    elif name == "install":
        parser.add_argument("--bin", metavar="DIR",
                            help="where the zero command goes (~/.local/bin)")
        parser.add_argument("--dir", metavar="DIR",
                            help="a release's install folder "
                                 "(~/.local/share/zero)")
    return parser


def plain_parser():
    parser = argparse.ArgumentParser(
        prog="zero",
        usage="zero [new | -r | -p TEXT] [--mode MODE] [--network {off,on}] [--model NAME]",
        description=textwrap.fill("Z.E.R.O., a general purpose agent. Commands: "
                                  + ", ".join(COMMANDS), 79),
        epilog="Connect another agent: zero connect",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("-r", "--resume", dest="r", action="store_true",
                        help="open the session list")
    parser.add_argument("-p", "--print", dest="p", metavar="TEXT",
                        help="zero session send TEXT: send, wait until the "
                             "session settles, print the answer (for scripts); "
                             "- reads stdin")
    commands.send_flags(parser)
    parser.add_argument("--version", action="version",
                        version=f"zero {changelog_version() or '(no CHANGELOG.md)'}",
                        help="this copy of ZERO's version")
    parser.add_argument("words", nargs="*", help=argparse.SUPPRESS)
    return parser


def parser_for(argv):
    """(parser, args): `args.command` is one of OWN_COMMANDS, "family" (commands.py's
    families), "tui" (`zero new`) or None (a bare `zero`, `-r` or `-p`)."""
    if argv and argv[0] in TUI_COMMANDS:
        parser = argparse.ArgumentParser(prog="zero")
        args = argparse.Namespace(command="tui", p=None, words=[])
        return parser, args
    # `zero mcp serve` is ZERO as an MCP server, its own entry; the rest of
    # `zero mcp` is the family of the MCP servers ZERO uses
    if argv and argv[0] in commands.FAMILIES and argv[:2] != ["mcp", "serve"]:
        parser = commands.parser()
        args = parser.parse_args(argv)
        args.command = "family"
        return parser, args
    if argv and argv[0] in OWN_COMMANDS:
        parser = own_parser(argv[0])
        args = parser.parse_args(argv[1:])
        args.command = argv[0]
        return parser, args
    parser = plain_parser()
    args = parser.parse_args(argv)
    args.command = None
    return parser, args


def argv_of(argv):
    return sys.argv[1:] if argv is None else argv


def run_home_command(command, top):
    script = ROOT / "home_update.py"
    enter([*own_python(), str(script), command, str(top)])


def main(argv=None, start_command=None, start_popen=subprocess.Popen, unit=None,
         systemd=None):
    """`start_command`, `start_popen`, `unit` and `systemd` are for tests: the
    server's argv, how a detached one is spawned, a throwaway unit name, and
    whether to use systemd (None: ask it)."""
    parser, args = parser_for(argv_of(argv))
    # `new` after the flags (`zero --mode workspace new`) opens the browser too
    if args.command is None and args.p is None and args.words == ["new"]:
        args.command, args.words = "tui", []
    if args.command is None and args.words:
        # A stray word would start a session: it is refused
        print(f"zero: unknown command {' '.join(args.words)!r}. Commands: "
              + ", ".join(COMMANDS) + ". To send a message: zero -p [TEXT]",
              file=sys.stderr)
        return 2
    if args.command == "completions":
        from apps.cli.completions import render
        parsers = {name: own_parser(name) for name in OWN_COMMANDS}
        print(render(args.shell, commands.parser(), plain_parser(), parsers, TUI_COMMANDS))
        return 0
    if args.command == "doctor" and (args.verify or args.home is not None):
        if not args.verify or args.home is None:
            parser.error("offline verification requires --verify --home PATH")
        return run_home_command("verify", args.home)
    if args.command == "update":
        if args.home is not None:
            return run_home_command("update", args.home)
        if args.check:
            return update.update(ROOT, check_only=True)
        return update.update(ROOT)
    if args.command == "install":
        return install(args.bin, args.dir)
    if args.command == "uninstall":
        return uninstall()
    if args.command == "connect":
        from apps.cli.connect import connect
        return connect(args.target)
    if args.command == "mcp":
        return run_mcp()
    if args.command in ("web", "app"):
        return run_http_door([args.command, *argv_of(argv)[1:]])
    if args.command == "http-door":
        more = ([] if args.idle_seconds is None
                else ["--idle-seconds", str(args.idle_seconds)])
        if args.output:
            more += ["--output", args.output]
        return run_http_door([args.action, *more])
    if args.command == "doctor":
        return run_doctor(as_json=args.json)
    if args.command == "tui" and argv_of(argv)[:1] == ["tui"]:
        return run_tui(argv_of(argv)[1:])
    has_attach = bool(getattr(args, "attach", None))
    if args.command == "tui" or (
        args.command is None and args.p is None and not has_attach
    ):
        return run_http_door(["web", *argv_of(argv)])
    if args.command is None and args.p is None and has_attach:
        args.p = ""
    paths = Paths()
    options = {"command": start_command, "popen": start_popen, "systemd": systemd,
               "report": lambda text: print(text, file=sys.stderr)}
    if unit is not None:
        options["unit"] = unit
    connection = Connection(paths, ensure=lambda: ensure_server(paths, **options))
    try:
        if args.command == "status":
            from apps.cli.status import render
            result = connection.status(session=args.session, verify=args.verify, terminal=not (args.json or args.open))
            if args.open:
                if not any(row["id"] == args.open for row in result["core"] + result["extensions"]):
                    parser.error("choose a row id shown by zero status")
                return run_tui(["--status", args.open] + (["--session", args.session] if args.session else []))
            return render(result, as_json=args.json)
        if args.command == "server":
            if args.action in ("hello", "status"):
                return server_status(paths, args.json)
            if args.action == "start":
                return server_start(paths, connection, args.json)
            if args.action == "stop":
                return server_stop(paths, force=args.force, as_json=args.json)
            run_server(args.model)
        elif args.command == "family":
            return commands.run(argv_of(argv), connection)
        else:
            workspace = (
                commands.workspace_of(args.cd)
                if (args.cd is not None or not getattr(args, "project", None))
                else None
            )
            return print_turn(connection, args, workspace)
    except (NotRunning, ProtocolError, LookupError, Hung, ValueError) as error:
        print(error, file=sys.stderr)
        return 1
    except OSError as error:
        # The socket's folder, say: a Unix socket's path can't pass 107 bytes
        print(f"ZERO: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
