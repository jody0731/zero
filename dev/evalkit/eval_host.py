# ruff: noqa: E402
"""The evals' server: evals/run.py
starts it with its own data and socket folders, and its sessions are made as
the evals need them (exam.py's eval_options): never the user's config.toml,
ZERO.md or saved permissions, the exam room's box in every mode, the folders
`--hide` names out of view, `--max-seconds` a turn: past it, the evals'
own clock stops the turn (EvalClock), since no limit in ZERO stops one.
`--throwaway DIR`: every session runs on the throwaway machine whose layers
are in DIR (throwaway.py), where the runner plants a task's files and
reads what changed. `--vm DIR`: every session on the throwaway VM whose state
disk is in DIR (vm.py), as root, for root tasks. `--told`: the machine's line
says this is a test.
`--refuse-asks`: nobody answers, so an ask the user would get is refused, as in
the old tasks' baseline. `--effort` overrides the shipped thinking effort.
"""

import argparse
import sys
import threading
import time
from pathlib import Path

if __name__ == "__main__":
    # Run as a script: ZERO's folder in place of this one, whose names (server,
    # agent) would hide ZERO's own
    sys.path[0] = str(Path(__file__).resolve().parents[2])

import settings
from dev.evalkit.exam import eval_options
from core.asking import PARK
from server.main import build_runtime
from server.server import AlreadyRunning, Server
from paths import Paths
from assembly import server_session

# The evals' model where a task names none: ZERO's code has no default


class EvalClock:
    """The evals' clock: a turn running past `max_seconds` is stopped, as a
    user's stop would (its outcome `interrupted`, "stop from the eval's
    clock"). A turn waiting on an ask isn't running, so its wait doesn't
    count."""

    def __init__(self, runtime, max_seconds, tick=1.0, clock=time.monotonic):
        self.runtime = runtime
        self.max_seconds = max_seconds
        self.tick = tick
        self.clock = clock
        # Each turn's seconds seen running, by the message that started it,
        # and when the clock last looked
        self.ran = {}
        self.looked_at = None

    def check(self):
        now = self.clock()
        tick = 0.0 if self.looked_at is None else now - self.looked_at
        self.looked_at = now
        for sid, (_, row) in list(self.runtime.running.items()):
            self.ran[row["id"]] = self.ran.get(row["id"], 0.0) + tick
            if self.ran[row["id"]] > self.max_seconds:
                self.runtime.stop_turn(sid, f"eval-clock:{row['id']}",
                                       "the eval's clock")

    def run(self):
        while True:
            time.sleep(self.tick)
            try:
                self.check()
            except Exception:
                pass

    def start(self):
        threading.Thread(target=self.run, name="eval-clock", daemon=True).start()
        return self


def eval_runtime(paths, hide=(), max_seconds=None, refuse_asks=False,
                 client=None, effort=None,
                 throwaway=None, vm=None, told=False, **options):
    """The evals' runtime: each session made by eval_options, on the shipped
    settings (with `effort` over the shipped value when given).
    `client(info)`: a session's model client. `throwaway`: the folder of the
    throwaway machine every session runs on, `vm` the throwaway VM's, or
    None; `told`: the machine's line says this is a test. `max_seconds`: a
    turn's time, kept by the EvalClock. `options` go to the runtime
    (server/main.py's build_runtime)."""
    shipped = dict(settings.DEFAULTS)
    if effort is not None:
        shipped["thinking_effort"] = effort

    def make(sid, info, log=None, ask=PARK):
        made = eval_options(info["mode"], hide, throwaway, vm, told)
        if client is not None:
            made["client"] = client(info)
        return server_session(
            paths, sid, info, log, None if refuse_asks else ask,
            config=lambda: shipped, unattended=refuse_asks, **made,
        )

    runtime = build_runtime(paths, make, config=lambda: shipped,
                            saved_permissions=None, mcp_servers=None,
                            **options)
    if max_seconds is not None:
        EvalClock(runtime, max_seconds).start()
    return runtime


def parser():
    parser = argparse.ArgumentParser(prog="evalkit/eval_host.py")
    parser.add_argument("--hide", nargs="*", default=[], action="extend",
                        help="folders out of the sessions' view")
    parser.add_argument("--max-seconds", type=float, help="a turn's time cap")
    parser.add_argument("--throwaway", metavar="DIR",
                        help="every session on the throwaway machine in DIR")
    parser.add_argument("--vm", metavar="DIR",
                        help="every session on the throwaway VM in DIR")
    parser.add_argument("--told", action="store_true",
                        help="the machine's line says this is a test")
    parser.add_argument("--refuse-asks", action="store_true",
                        help="nobody answers; the user's asks are refused")
    parser.add_argument("--effort",
                        help="the agent's thinking")
    return parser


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        paths = Paths()
        runtime = eval_runtime(paths, args.hide, args.max_seconds,
                               args.refuse_asks, effort=args.effort,
                               throwaway=args.throwaway, vm=args.vm,
                               told=args.told)
        Server(runtime, paths).serve()
    except (AlreadyRunning, settings.SettingsError) as error:
        print(error, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
