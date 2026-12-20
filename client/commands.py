"""Shared conversation commands, available without loading the server."""

from protocol.commands import COMMANDS, INIT
from protocol.messages import NETWORK

__all__ = ["COMMANDS", "INIT", "network_flag", "launch_arguments"]


def network_flag(parser):
    parser.add_argument("--network", choices=NETWORK["enum"],
                        help="network access (off or on)")


def launch_arguments(parser, *, mode_help=None):
    """Both dispatchers accept the same desktop folder, session and draft flags."""
    parser.add_argument("destination", nargs="?", metavar="new|DIR",
                        help="start a new draft, or open a folder in the desktop app")
    parser.add_argument("-r", "--resume", action="store_true")
    parser.add_argument("--session")
    parser.add_argument("--cd")
    parser.add_argument("--model")
    parser.add_argument("--mode", help=mode_help)
    network_flag(parser)
    parser.add_argument("--thinking-effort", "--effort")
