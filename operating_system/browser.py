"""Launch Chrome with inherited, private pipes or an explicit visible-window gate."""

from contextlib import contextmanager, ExitStack
import os
from pathlib import Path
import shutil
import subprocess

from operating_system import SYSTEM


def executable():
    if override := os.environ.get("ZERO_BROWSER_EXECUTABLE"):
        return shutil.which(override)
    names = ("google-chrome-stable", "google-chrome", "chromium", "chromium-browser")
    if SYSTEM == "windows":
        names = ("chrome.exe", "msedge.exe", *(
            str(Path(os.environ[key]) / application)
            for key in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA") if key in os.environ
            for application in ("Google/Chrome/Application/chrome.exe", "Microsoft/Edge/Application/msedge.exe")
        ))
    elif SYSTEM == "macos":
        names = tuple(str(folder / (name + ".app") / "Contents" / "MacOS" / name)
                      for folder in (Path("/Applications"), Path.home() / "Applications")
                      for name in ("Google Chrome", "Chromium", "Microsoft Edge"))
    return next((found for name in names if (found := shutil.which(name))), None)


def has_display():
    return SYSTEM != "linux" or bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


def inherited_fd(fd, pipes):
    if SYSTEM != "windows" and fd < 5:
        import fcntl
        # Chrome needs 3 and 4 free for the child's redirections.
        with ExitStack() as original:
            original.callback(os.close, fd)
            fd = fcntl.fcntl(fd, fcntl.F_DUPFD_CLOEXEC, 5)
    pipes.callback(os.close, fd)
    return fd


def ready(fd, delay_ms, *, write=False):
    if SYSTEM == "windows":
        from operating_system.windows.browser import pipe_ready
        return pipe_ready(fd, delay_ms, write=write)
    import select
    poll = select.poll()
    poll.register(fd, select.POLLOUT if write else select.POLLIN)
    return bool(poll.poll(delay_ms))


class Chrome:
    def __init__(self, launcher):
        self.launcher = launcher

    def redirected(self, argv, env, script, pass_fds):
        return self.launcher(
            ["/bin/bash", "-c", script, "chrome", *argv], env=env,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            pass_fds=pass_fds,
        )

    def headless(self, argv, env):
        with ExitStack() as parent, ExitStack() as child:
            chrome_input, write_fd = os.pipe()
            parent.callback(os.close, write_fd)
            chrome_input = inherited_fd(chrome_input, child)
            read_fd, chrome_output = os.pipe()
            parent.callback(os.close, read_fd)
            chrome_output = inherited_fd(chrome_output, child)
            if SYSTEM == "windows":
                from operating_system.windows.browser import launch
                process = launch(self.launcher, argv, env, chrome_input, chrome_output)
            else:
                script = f'exec "$@" 3<&{chrome_input} 4>&{chrome_output} {chrome_input}<&- {chrome_output}>&-'
                process = self.redirected(argv, env, script, (chrome_input, chrome_output))
            parent.pop_all()
            return process, read_fd, write_fd

    @contextmanager
    def visible(self, argv, env):
        # The child can start interacting with the display only after recording its PID.
        if SYSTEM == "windows":
            from operating_system.windows.browser import suspended
            with suspended(argv, env) as process:
                yield process
            return
        with ExitStack() as gate:
            start_fd, release_fd = os.pipe()
            gate.callback(os.close, release_fd)
            start_fd = inherited_fd(start_fd, gate)
            script = f'read -r <&{start_fd} && exec "$@" {start_fd}<&-'
            process = self.redirected(argv, env, script, (start_fd,))
            yield process
            os.write(release_fd, b"\n")
