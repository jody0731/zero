"""Job lifetime, token checks and concurrent stdio for native commands."""

from contextlib import ExitStack, suppress
import ctypes as c
from ctypes import wintypes as w
from dataclasses import replace
from functools import partial
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time

from operating_system.contracts import SandboxError, SpawnSpec
from operating_system.inputs import stage_inputs
from operating_system.windows import access, api, job, shell


class Process:
    def __init__(self, spec, *, container=False, toolchain=()):
        self.lock = threading.RLock()
        self.returncode = None
        self.workers = []
        self.buffers = {}
        stage_inputs(spec.plan)
        with ExitStack() as resources:
            if spec.script is not None:
                # Create and retire the script with the process, including spawn errors
                # and foreground commands handed over to background jobs.
                script = resources.enter_context(tempfile.NamedTemporaryFile(
                    suffix=".ps1", dir=spec.script.folder, delete_on_close=False,
                ))
                script.write(spec.script.content)
                script.close()
                workspace = str(spec.cwd or spec.plan.workspace)
                spec = replace(spec, argv=(*spec.argv, script.name, workspace))
            self.args = spec.argv
            token = capability = desktop = check = None
            if container or spec.plan.writable is not None:
                plan = replace(spec.plan, readable=(*spec.plan.readable, *spec.extra_readable))
                view = ()
                if container:
                    capability = access.app_container(resources)
                else:
                    if not plan.host_reads:
                        view = resources.enter_context(access.read_view(plan))
                    token, capability = access.restrict(resources, host_reads=plan.host_reads, view=view)
                site = Path(__file__).with_name("python")
                if container and plan.write_roots:
                    toolchain = (*toolchain, site)
                access.apply(resources, capability, plan, container=container, toolchain=toolchain, view=view)
                env = dict(spec.environment)
                if plan.network == "on" and not container:
                    # Restricting SIDs prevent Schannel credential acquisition. Git
                    # for Windows includes a certificate-verifying OpenSSL backend.
                    index = int(env.get("GIT_CONFIG_COUNT", "0"))
                    env[f"GIT_CONFIG_KEY_{index}"] = "http.sslBackend"
                    env[f"GIT_CONFIG_VALUE_{index}"] = "openssl"
                    env["GIT_CONFIG_COUNT"] = str(index + 1)
                if plan.write_roots:
                    # Python subprocesses inherit the same two-part access check.
                    env["PYTHONPATH"] = os.pathsep.join(filter(None, (str(site), env.get("PYTHONPATH"))))
                    env["ZERO_PRIVATE_DIRECTORY_SIDS"] = f"{api.user_sid()},{api.sid_text(capability)}"
                spec = replace(spec, environment=tuple(env.items()))
                desktop = access.isolated_desktop(resources, capability)
                check = partial(access.check_token, container=container)
            elif spec.plan.network != "on":
                raise SandboxError("An offline command requires an isolated network.")
            self.job = job.allocate(spec)
            resources.callback(job.release, self.job)
            child, self.stdin, self.stdout, self.stderr = job.launch(
                spec, job=self.job, token=token, container=capability if container else None,
                desktop_name=desktop, check_token=check,
            )
            self.handle = child.handle
            self.pid = child.pid
            resources.callback(api.close_handle, child.handle)
            self.resources = resources.pop_all()

    def poll(self):
        try:
            return self.wait(0)
        except subprocess.TimeoutExpired:
            return None

    def wait(self, timeout=None):
        with self.lock:
            if self.returncode is not None:
                return self.returncode
            handle = w.HANDLE()
            process = api.current_process()
            api.checked(duplicate_handle(process, self.handle, process, c.byref(handle), 0, False, 2))
        try:
            ms = job.INFINITE if timeout is None else max(0, min(job.INFINITE - 1, int(timeout * 1000)))
            result = api.wait_for(handle, ms)
            if result == 258:
                raise subprocess.TimeoutExpired(self.args, timeout)
            if result:
                raise c.WinError(c.get_last_error())
            code = w.DWORD()
            api.checked(job.exit_code(handle, c.byref(code)))
            with self.lock:
                if self.returncode is None:
                    self.returncode = code.value
                    self.resources.close()
                return self.returncode
        finally:
            api.close_handle(handle)

    def kill(self):
        with self.lock:
            if self.returncode is None:
                api.checked(job.terminate_job(self.job, 1))

    def terminate(self):
        self.kill()

    def communicate(self, input=None, timeout=None):
        deadline = None if timeout is None else time.monotonic() + timeout

        def transfer(name, stream):
            with stream:
                if name == "stdin":
                    with suppress(BrokenPipeError):
                        if input:
                            stream.write(input)
                else:
                    self.buffers[name] = stream.read()

        if not self.workers:
            for name in ("stdout", "stderr", "stdin"):
                stream = getattr(self, name)
                if stream is not None:
                    worker = threading.Thread(target=transfer, args=(name, stream),
                                              name="command " + name, daemon=True)
                    worker.start()
                    self.workers.append(worker)
        self.wait(timeout)
        for worker in self.workers:
            worker.join(None if deadline is None else max(0, deadline - time.monotonic()))
            if worker.is_alive():
                raise subprocess.TimeoutExpired(self.args, timeout)
        return self.buffers.get("stdout"), self.buffers.get("stderr")


duplicate_handle = api.function(api.kernel, "DuplicateHandle", w.BOOL, w.HANDLE, w.HANDLE,
                                w.HANDLE, api.POINTER, w.DWORD, w.BOOL, w.DWORD)


def cause_of(message):
    return f"Windows could not start the command: {message}"


def failed_to_start(exit_code, output_head):
    # CreateProcess and the pre-resume checks report failures synchronously.
    return False


class Sandbox:
    def spawn(self, spec: SpawnSpec):
        from operating_system import offline_interpreter_problem, probe
        from operating_system.windows.profile import tool_paths
        host = spec.plan.host_reads or spec.plan.writable is None
        interpreter = not spec.script and Path(spec.argv[0]) == Path(sys.executable)
        mode = "full" if host else "workspace"
        if interpreter and spec.plan.network == "off":
            problem = offline_interpreter_problem(mode)
        else:
            problem = probe().sandbox.unavailable(mode=mode, network=spec.plan.network)
        if problem:
            raise SandboxError(problem)
        container = spec.plan.network == "off" or (
            not host and (
                spec.script.system_tls if spec.script else Path(spec.argv[0]).name.lower() in ("curl", "curl.exe")
            )
        )
        if container and interpreter and spec.plan.reader:
            # The generic reader bind list includes overlapping Python
            # prefixes and their parents. The interpreter toolchain already
            # covers the executable, DLLs and libraries on Windows.
            spec = replace(spec, plan=replace(spec.plan, runtime=()))
        toolchain = ()
        if container:
            if interpreter:
                toolchain = tool_paths(sys.executable)
            elif spec.plan.network == "on":
                toolchain = tool_paths(spec.argv[0])
            else:
                env = dict(spec.environment)
                if env.get("PATH") == os.environ.get("PATH"):
                    env["PATH"] = shell.current_path()
                    spec = replace(spec, environment=tuple(env.items()))
                toolchain = tool_paths(search=env.get("PATH"))
        return Process(spec, container=container, toolchain=toolchain)
