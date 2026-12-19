"""Run an offline utility with isolated inputs and one writable output directory."""

import os
from pathlib import Path
import subprocess

from operating_system import Sandbox
from operating_system.capture import collect
from operating_system.contracts import MountPlan, SpawnSpec


def prepare(argv, directory, *, inputs, control, env):
    directory = Path(directory).resolve()
    home = Path.home().resolve()
    hidden = tuple(dict.fromkeys(path.resolve() for path in control))
    exe = Path(argv[0]).resolve()
    runtime = []
    for path in (exe.parent.parent, exe):
        if path == path.parent or path in (home, home / ".local"):
            continue
        if any(path.is_relative_to(cover) or cover.is_relative_to(path) for cover in hidden):
            continue
        if path == exe or (path.is_relative_to(home) and (path / "pyvenv.cfg").is_file()):
            runtime.append(path)
    plan = MountPlan(directory, None, (), hidden, tuple(runtime), (), "off",
                     custody=(control.custody.resolve(),), reader=directory, runtime=tuple(runtime),
                     inputs=tuple(inputs))
    environment = dict(env or {})
    environment.update(dict.fromkeys(("HOME", "TMPDIR", "TMP", "TEMP", "XDG_CACHE_HOME"), str(directory)))
    environment.setdefault("PATH", os.environ.get("PATH", os.defpath))
    return SpawnSpec(tuple(map(str, argv)), plan, tuple(environment.items()),
                     subprocess.DEVNULL, subprocess.PIPE, subprocess.PIPE, directory)


def run(spec, timeout):
    return collect(Sandbox().spawn(spec), spec, text=True, timeout=timeout)
