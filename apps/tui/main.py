"""The full screen's own entry: `zero`, `zero new` and `zero -r`. The command
line (apps/cli/main.py) execs this file in its place with the words it was
given, as it does server/main.py and apps/mcp/main.py, so the command line never
loads the full screen, nor the full screen the command line.

Usage:
    zero tui [new] [-r] [--mode MODE] [--network {off,on}] [--model NAME]
"""

import argparse
import sys
from pathlib import Path

if __name__ == "__main__":
    # Run as a script: ZERO's folder in place of this one, whose names
    # (config, main) would hide ZERO's own
    folder = str(Path(__file__).resolve().parents[2])
    # With -I (ZERO's own Pythons), which leaves this one out, before
    # the rest
    if sys.flags.safe_path:
        sys.path.insert(0, folder)
    else:
        sys.path[0] = folder
    if (Path(folder).parent / "release.json").is_file():
        from installation.install_folder import hold_engine
        hold_engine()

import settings  # noqa: E402
from client import session_list  # noqa: E402
from client.commands import network_flag
from client.connection import Connection, NotRunning, ProtocolError  # noqa: E402
from client.launcher import Hung, ensure_server  # noqa: E402
from paths import Paths  # noqa: E402

# The server checks a mode's name: the full screen knows no modes of its own
MODES_HELP = "the mode the session starts in (/mode in zero lists them)"


def parser():
    parser = argparse.ArgumentParser(
        prog="zero tui",
        description="ZERO's full screen: this folder's latest session, a new "
        "one (new) or the session list (-r).",
    )
    parser.add_argument("new", nargs="?", choices=("new",),
                        help="a new session, this folder its workspace")
    parser.add_argument("-r", "--resume", dest="r", action="store_true",
                        help="open the session list")
    parser.add_argument("--mode", help=MODES_HELP)
    network_flag(parser)
    parser.add_argument("--model", help="the model the session starts with")
    parser.add_argument("--status", metavar="ROW", help="open a setting from zero status")
    parser.add_argument("--session", help="the session to inspect")
    return parser


def interactive(connection, args, workspace, older):
    """Which session the full screen opens: at a volume root, the last one the user
    worked in; elsewhere that folder's latest, or a new one made on the first
    message. `zero new` a new one; `-r` the list."""
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise LookupError("zero needs a terminal; scripts use: zero -p [TEXT]")
    greeting = connection.hello()
    defaults = {name: greeting.get(name) for name in (
        "mode", "modes", "network", "networks", "model", "default_model",
    )}
    defaults["updates"] = "updates" in (greeting.get("features") or ()) and not greeting.get("development")
    listed, _ = connection.settings()
    defaults.update({row["name"]: row["value"] for row in listed if row["name"] == "queue_messages"})
    session, show_list = None, False
    if args.status or args.session:
        session = args.session
    elif not args.new:
        live = connection.sessions(archived=False)
        session, show_list = session_list.session_to_open(
            workspace, greeting.get("last_session"), live)
        show_list = show_list or args.r
    # Textual loads only here, once the words are known to be right
    from apps.tui.app import run_full_screen

    return run_full_screen(
        connection, workspace, session=session, mode=args.mode, model=args.model,
        defaults=defaults, show_list=show_list, older=older, network=args.network,
        status_target=args.status,
    )


def main(argv=None):
    args = parser().parse_args(sys.argv[1:] if argv is None else argv)
    paths = Paths()
    # Whether a busy server of older code stays until it is idle, as the
    # launcher said (the status line shows it)
    older_kept = []

    def report(text):
        print(text, file=sys.stderr)

    try:
        connection = Connection(paths, ensure=lambda: ensure_server(
            paths, report=report, kept_older=lambda: older_kept.append(True)))
        return interactive(
            connection, args, str(Path.cwd().resolve()),
            older=lambda: bool(older_kept),
        )
    except (NotRunning, ProtocolError, LookupError, Hung,
            settings.SettingsError) as error:
        print(error, file=sys.stderr)
        return 1
    except OSError as error:
        # The socket's folder, say: a Unix socket's path can't pass 107 bytes
        print(f"ZERO: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
