"""Follow live terminal groups through shell job-control changes."""

from pathlib import Path

from operating_system import posix_interactive_terminal


class InteractiveTerminal(posix_interactive_terminal.InteractiveTerminal):
    @staticmethod
    def attached(session, groups, *, terminal=None):
        live = set()
        for path in Path("/proc").iterdir():
            if not path.name.isdecimal():
                continue
            try:
                fields = (path / "stat").read_bytes().rsplit(b") ", 1)[1].split()
                if fields[0] == b"Z" or int(fields[3]) != session:
                    continue
                group = int(fields[2])
                if group in groups or (terminal and holds_terminal(path, terminal)):
                    live.add(group)
            except (OSError, IndexError, ValueError):
                continue
        return live


def holds_terminal(process, terminal):
    for descriptor in (process / "fd").iterdir():
        try:
            if descriptor.samefile(terminal) or descriptor.samefile("/dev/tty"):
                return True
        except OSError:
            continue
    return False
