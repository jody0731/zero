"""Materialize private inputs for readers on systems without bind mounts."""

import shutil

from operating_system.contracts import SandboxError


def stage_inputs(plan):
    for source, destination in plan.inputs:
        if plan.reader is None or not destination.parent.resolve().is_relative_to(plan.reader):
            raise SandboxError("An isolated input needs a private destination.")
        if not source.is_file():
            raise SandboxError("An isolated input must be a regular file.")
        # An existing file, hardlink or symlink must never become an overwrite target.
        with source.open("rb") as stream, destination.open("xb") as out:
            shutil.copyfileobj(stream, out)
