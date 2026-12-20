"""The sandbox's service in ZERO's server (server/services.py): at the
server's start, the scratch folders an earlier server on the same home left
are removed. A server that stops removes its sessions' (sandbox.Scratch); one
killed (SIGKILL, a power cut) can't. One server runs on a home, and this runs
once it holds the home's lock, so every folder with the home's mark is then
a leftover; another home's server, or another ZERO, marks its own.
"""

import os
from pathlib import Path
import shutil

from server.services import Service
from components.sandbox.check import why_it_cant_start
from components.sandbox.sandbox import Sandbox, Scratch, Unsandboxed, admit_workspace, scratch_left, scratch_prefix


class SandboxService(Service):
    name = "sandbox"

    def status_rows(self, view):
        from components.sandbox.check import shell_status
        available, detail = shell_status(view.values, view.verify)
        view.add("shell", "Sandbox & Shell", detail, "health", "sandbox",
                 group="core", live=available, failed=not available)

    def confinement_error(self):
        return why_it_cant_start()

    def interpreter(self, workspace, *, mode, network, writable_paths=None, managed_worktree=None,
                    agent_workspace=None):
        """Scripts execute inside the commissioner's writable and network limits."""
        admitted = admit_workspace(workspace)
        if admitted.identity is None or admitted.path == admitted.path.parent:
            raise ValueError("A confined script requires an existing workspace.")
        if mode not in self.runtime.modes or network not in ("off", "on"):
            raise ValueError("Invalid interpreter ceiling.")
        if mode == "workspace" and writable_paths is not None:
            writable_paths = [
                str(path) for path in map(Path, writable_paths)
                if path.resolve().is_relative_to(admitted.path)
            ]
        box = Unsandboxed if mode == "full" and writable_paths is None else Sandbox
        sandbox = box(
            admitted.path, scratch=Scratch(scratch_prefix(self.runtime.paths.home)),
            control_paths=self.runtime.paths.control, host_access=mode == "full",
            workspace_identity=admitted.identity, requires_existing_workspace=True,
            read_only=mode == "readOnly", writable_paths=writable_paths,
            managed_worktree=managed_worktree, allow_network=network == "on",
        )
        sandbox.agent_workspace = agent_workspace
        environment = {
            **dict.fromkeys(("HOME", "TMPDIR", "TEMP", "TMP"), sandbox.private_tmp()),
            "PATH": os.defpath, "LANG": "C.UTF-8",
        }
        return sandbox, environment

    def begin(self):
        for folder in scratch_left(self.runtime.paths.home):
            shutil.rmtree(folder, ignore_errors=True)
