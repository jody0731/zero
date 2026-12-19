"""Run a bash command and signal successful handoff through the setup pipe."""

from operating_system.contracts import ShellCommand


BACKGROUND_SHELL = r"""printf '\000' >&2 && exec bash -c "$1" 2>&1"""


def command(text, scratch, *, background):
    if background:
        return ShellCommand(("/bin/sh", "-c", BACKGROUND_SHELL, "zero", text))
    return ShellCommand(("bash", "-c", text))


signals_ready = True
