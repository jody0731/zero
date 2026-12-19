"""Seatbelt rules applied by the child before its executable starts."""

import json
import os
from pathlib import Path
import subprocess

from operating_system.contracts import SandboxError, SpawnSpec
from operating_system.inputs import stage_inputs
from operating_system.posix_limits import worker_command


EXECUTABLE = "/usr/bin/sandbox-exec"


def canonical(path):
    return Path(os.path.realpath(path))


def profile(plan, *, extra_readable=()):
    """Order by path depth, so restoring a checkout never exposes a nested custody."""
    rules = ["(version 1)", "(allow default)"]
    if plan.network == "off":
        rules.append("(deny network*)")
    else:
        for name in ("com.apple.system.opendirectoryd.libinfo", "com.apple.trustd"):
            rules.append(f'(allow mach-lookup (global-name "{name}"))')
    if plan.write_roots is None:
        return "\n".join(rules)
    rules += ["(deny file-write*)", '(allow file-write* (literal "/dev/null"))']

    def entries(values):
        return set(map(canonical, values))

    early = entries(plan.early_covers)
    hidden = entries((*plan.hidden, *plan.custody))
    restored = entries((*plan.readable, *extra_readable))
    protected = entries((*plan.protected, *plan.checkouts))
    writable = entries(plan.write_roots)
    workspace = canonical(plan.workspace)
    if any(workspace.is_relative_to(folder) for folder in early):
        restored.add(workspace)
    for folder in entries(plan.runtime):
        if any(folder.is_relative_to(covered) for covered in early):
            restored.add(folder)
    if plan.scratch:
        restored.add(canonical(plan.scratch))
    if plan.reader:
        restored.add(canonical(plan.reader))
        protected.update(entries(target for _, target in plan.inputs))
    if plan.worktree:
        protected.add(canonical(plan.worktree.common_dir))
    # A nested write root cannot restore a denied directory unless explicitly shown.
    for path in sorted(early | hidden | protected | restored | writable,
                       key=lambda item: (len(item.parts), str(item))):
        name = json.dumps(str(path), ensure_ascii=False)
        scope = f"(subpath {name})"
        if path in early or path in hidden:
            rules.append(f"(deny file-read* file-write* {scope})")
            continue
        ancestor = max((h for h in hidden if path.is_relative_to(h)),
                       key=lambda h: len(h.parts), default=None)
        if ancestor and not any(
            path.is_relative_to(root) and root.is_relative_to(ancestor) and root != ancestor
            for root in restored
        ):
            continue
        if path in restored:
            rules.append(f"(allow file-read* {scope})")
            if path not in writable:
                rules.append(f"(deny file-write* {scope})")
        if path in writable:
            rules.append(f"(allow file-write* {scope})")
        if path in protected:
            rules.append(f"(deny file-write* {scope})")
    return "\n".join(rules)


def cause_of(message):
    return f"Seatbelt could not start: {message}"


def failed_to_start(exit_code, output_head):
    return bool(exit_code and output_head.startswith(("sandbox-exec:", "sandbox_apply:")))


class Sandbox:
    def spawn(self, spec: SpawnSpec):
        from operating_system import probe
        problem = probe().sandbox.unavailable(network=spec.plan.network)
        if problem:
            raise SandboxError(problem)
        stage_inputs(spec.plan)
        policy = profile(spec.plan, extra_readable=spec.extra_readable)
        argv = [EXECUTABLE, "-p", policy, *worker_command(spec, relative_address_space=True)]
        return subprocess.Popen(
            argv, cwd=canonical(spec.cwd or spec.plan.workspace), env=dict(spec.environment),
            stdin=spec.stdin, stdout=spec.stdout, stderr=spec.stderr, close_fds=True,
            start_new_session=spec.session,
        )
