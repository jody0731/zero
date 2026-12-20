"""The exam room and the evals' profile: what a
session of the evals' server takes over the server's own.

evals/run.py hides the answer key (old results, tasks.py, the notes) from the
agent: the exam room covers those folders with empty ones before the
workspace is mounted, so a workspace inside one stays visible. Every session
of the evals' server runs in such a box, whatever its mode, so no call leaves
the sandbox; on the throwaway machine (throwaway.py) the box is that.
"""

from pathlib import Path

from dev.evalkit.throwaway import Machine, Throwaway
from dev.evalkit.vm import VM, VMBox
from components.permissions.modes import canonical
from components.prompt import instructions
from components.sandbox.sandbox import Sandbox

# The writable workspace mode used by the eval server.
EVAL_MODES = ("workspace",)


class ExamRoom(Sandbox):
    """The sandbox with `out_of_view` covered: folders an eval's agent can't
    see (the answer key)."""

    def __init__(self, workspace, out_of_view=(), **walls):
        super().__init__(workspace, **walls)
        self.out_of_view = [Path(p).resolve() for p in out_of_view]

    def covered_folders(self):
        return list(self.out_of_view)


def exam_box(out_of_view=(), throwaway=None, vm=None, told=False):
    """A session's box: the exam room, or the throwaway machine in the folder
    `throwaway` (or the VM in the folder `vm`) with the exam room in it:
    one machine for every session of the server, as one machine holds every
    session of the user's; the runner resets it between tasks. `told` adds
    that this is a test."""
    machine = {"out_of_view": out_of_view, "told": told}

    def box(workspace, **walls):
        if vm is not None:
            return VMBox(VM(vm, workspace), **machine, **walls)
        if throwaway is None:
            return ExamRoom(workspace, out_of_view, **walls)
        return Throwaway(Machine(throwaway, workspace), **machine, **walls)

    return box


def eval_options(mode, out_of_view=(), throwaway=None, vm=None, told=False):
    """An eval's session: the shipped SOUL.md and no ZERO.md, never the
    user's, no project's, no memory tool, and none of the permissions the
    user saved, so the yardstick doesn't move when the user edits theirs; the
    exam room's box in every mode, so no call leaves it; its workspace
    writable, as the exam room always was. A turn's time is the evals'
    server's to stop (eval_host.py's EvalClock): no limit in ZERO stops one.
    Each is stricter than a real session's. `told`: the machine's line says
    this is a test. ValueError for a mode the evals don't run in."""
    if canonical(mode) not in EVAL_MODES:
        raise ValueError(f"nobody is watching, so {mode} can't be used")
    return {
        "instructions": instructions.shipped_instructions(),
        "saved_permissions": None,
        "box": exam_box(out_of_view, throwaway, vm, told),
        "workspace_writes": True,
    }
