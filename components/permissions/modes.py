"""The modes: each a sandbox and who decides an ask, least to most
permissive. Adding, removing or replacing a mode is one row of MODES; what each
loads is the assembly's.
"""

from dataclasses import dataclass, replace

from components.permissions.prompts import PROMPTS


@dataclass(frozen=True)
class Mode:
    # "read-only", "workspace", or None for no sandbox
    sandbox: str | None
    # Whether the sandbox's asks apply (leaving it)
    asks: bool
    # Who decides a general ask: "nobody" (refused), "user", or None
    decides: str | None
    # What it is, in a line, for the user (apps show it: the server sends it)
    about: str = ""
    in_cycle: bool = True


# Least to most permissive
MODES = {
    "readOnly": Mode("read-only", True, "nobody", "read-only workspace; crossings refused"),
    "workspace": Mode("workspace", True, "user", "workspace writable; approval needed outside"),
    "full": Mode(None, False, None, "full filesystem access", False),
}
NETWORKS = ("off", "on")
NETWORK_ABOUT = {
    "off": "web tools off; shell network isolated",
    "on": "public, localhost and LAN access",
}


def canonical(mode):
    """The mode, checked; ValueError if unknown."""
    if not isinstance(mode, str) or mode not in MODES:
        raise ValueError(f"unknown mode {mode!r}; modes: {tuple(MODES)}")
    return mode


def canonical_network(network):
    """The network setting, checked; ValueError if unknown."""
    if network not in NETWORKS:
        raise ValueError(f"unknown network {network!r}; choices: {NETWORKS}")
    return network


def mode_spec(mode, *, unattended):
    """Attendance selects an approver without changing filesystem authority."""
    spec = MODES[canonical(mode)]
    if unattended and spec.decides == "user":
        return replace(spec, decides="nobody")
    return spec


def answers_line(mode, runs_as=None, *, unattended=False):
    """The environment's mode and who decides permission requests.
    `runs_as` includes any tighter offline confinement."""
    runs_as = runs_as or mode
    decides = mode_spec(runs_as, unattended=unattended).decides
    answer = PROMPTS.text(decides or "full")
    if runs_as != mode:
        answer = PROMPTS.text("reduced_mode", mode=runs_as, answer=answer)
    return f"{mode} — {answer}"


def mode_rows():
    """Modes in order of authority. The cycle skips the bare mode."""
    return [{"name": name, "about": mode.about, "in_cycle": mode.in_cycle}
            for name, mode in MODES.items()]


def network_rows():
    return [{"name": name, "about": NETWORK_ABOUT[name]} for name in NETWORKS]


def network_line(network):
    return f"{network} — " + PROMPTS.text("network_" + network)
