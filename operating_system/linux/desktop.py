"""The desktop backend door and its Linux virtual and live implementations."""

import io
import os
import re
import selectors
import shlex
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from xml.sax.saxutils import escape


from operating_system.display_lock import is_wayland_env
from operating_system.display import Bounds, RawCapture, DesktopBackend, DisplayGeometryChanged, POINTERS
from operating_system.linux.kwin import KWin, session_bus
from operating_system.linux.processes import SPAWNER, VIRTUAL_DESKTOP, stop_process_tree, wait_for
from operating_system.linux.uinput import INPUT_DEVICE, UInput
from operating_system.linux.x11 import X11Display, library_available
from operating_system.linux.files import write_temporary

X11_SOCKETS = Path("/tmp/.X11-unix")
WAYLAND_SOCKET = "wayland-zero"
CAPTURE_TIMEOUT_SECONDS = 8
CAPTURE_STDERR_BYTES = 2048


def virtual_choices():
    if not (library_available("libX11.so.6") and library_available("libXtst.so.6")):
        return ()
    choices = []
    if all(shutil.which(name) for name in ("kwin_wayland", "Xwayland", "dbus-daemon", "spectacle")):
        choices.append("kwin_wayland")
    if shutil.which("Xvfb"):
        choices.append("Xvfb")
    return tuple(choices)


def live_choices(env):
    if is_wayland_env(env):
        capture = ("spectacle" if shutil.which("spectacle") and session_bus(env)
                   else "grim" if shutil.which("grim") else "")
        return capture, INPUT_DEVICE if os.access(INPUT_DEVICE, os.W_OK) else ""
    x11 = env.get("DISPLAY") and library_available("libX11.so.6")
    return ("X11" if x11 else "", "libXtst" if x11 and library_available("libXtst.so.6") else "")


def display_env(env):
    if env is None:
        env = {name: os.environ[name] for name in ("HOME", "PATH", "LANG", "USER") if name in os.environ}
    # The desktop workers set their own display, runtime directory and bus.
    return {name: value for name, value in env.items()
            if name not in (*POINTERS, "WAYLAND_SOCKET", "QT_QPA_PLATFORM")}


def capture_png(binary, arguments, env):
    with tempfile.TemporaryDirectory(prefix="zero-computer-capture-") as tmp:
        path = Path(tmp) / "frame.png"
        command = [binary, *arguments, str(path)]
        with subprocess.Popen(
            command, env=env, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
        ) as proc:
            deadline = time.monotonic() + CAPTURE_TIMEOUT_SECONDS
            diagnostic = b""
            try:
                with selectors.DefaultSelector() as selector:
                    selector.register(proc.stderr, selectors.EVENT_READ)
                    while True:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0 or not selector.select(remaining):
                            raise subprocess.TimeoutExpired(command, CAPTURE_TIMEOUT_SECONDS)
                        chunk = os.read(proc.stderr.fileno(), CAPTURE_STDERR_BYTES)
                        if not chunk:
                            break
                        diagnostic = (diagnostic + chunk)[-CAPTURE_STDERR_BYTES:]
                proc.wait(timeout=max(0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                proc.kill()
                detail = diagnostic.decode(errors="replace").strip()
                message = f"{Path(binary).name} capture exceeded {CAPTURE_TIMEOUT_SECONDS:g} seconds."
                raise TimeoutError(f"{message} {detail}".strip()) from None
            except BaseException:
                proc.kill()
                raise
        if proc.returncode != 0 or not path.is_file():
            detail = diagnostic.decode(errors="replace").strip()
            message = f"{Path(binary).name} could not capture the display."
            raise OSError(f"{message} {detail}".strip())
        return path.read_bytes()


def spectacle_capture(env, *, screen=False):
    binary = shutil.which("spectacle")
    if binary is None:
        raise OSError("Spectacle is unavailable.")
    return capture_png(binary, ["-b", "-n", "-m" if screen else "-f", "-o"],
                       {**env, "QT_QPA_PLATFORM": "wayland"})


class LinuxDesktop(DesktopBackend):
    def click(self, coordinate, *, expected_bounds=None):
        self.input(expected_bounds=expected_bounds).click(coordinate)

    def double_click(self, coordinate, *, expected_bounds=None):
        self.input(expected_bounds=expected_bounds).click(coordinate, count=2)

    def right_click(self, coordinate, *, expected_bounds=None):
        self.input(expected_bounds=expected_bounds).click(coordinate, button=3)

    def drag(self, start, end, *, expected_bounds=None):
        self.input(expected_bounds=expected_bounds).drag(start, end)

    def scroll(self, direction, amount, coordinate=None, *, expected_bounds=None):
        self.input(expected_bounds=expected_bounds).scroll(direction, amount, coordinate)

    def type_text(self, text):
        self.input().type_text(text)

    def press_key(self, key):
        self.input().press_key(key)


class VirtualDesktop(LinuxDesktop):
    def __init__(self, width, height, *, launcher=None, environment=None):
        self.environment = environment
        self.width, self.height = width, height
        self.launcher = SPAWNER.popen if launcher is None else launcher
        self.folder = None
        self.env = None
        self.desktop_env = None
        self.compositor = None
        self.bus = None
        self.x11 = None
        self.kwin = None
        self.apps = []

    @classmethod
    def is_available(cls):
        return bool(virtual_choices())

    def start(self):
        if self.compositor is not None and self.compositor.poll() is None:
            return
        self.close()
        choices = virtual_choices()
        if not choices:
            raise OSError("The virtual desktop needs KWin with Xwayland and Spectacle, or Xvfb.")
        env = display_env(self.environment)
        for name in choices:
            self.folder = Path(tempfile.mkdtemp(prefix="zero-desktop-", dir="/tmp"))
            try:
                worker_env = {**env, VIRTUAL_DESKTOP: str(self.folder)}
                if name == "kwin_wayland":
                    self.start_kwin(worker_env)
                else:
                    self.start_xvfb(worker_env)
                self.x11 = wait_for(self.compositor, self.open_x11, "The virtual X11 display")
                if name == "kwin_wayland":
                    # The first pointer motion binds Xwayland's EIS device asynchronously.
                    self.x11.warm()
                    # A compositor can accept windows but decline capture. Test
                    # its own blank virtual screen before committing any apps.
                    self.capture_raw("screen")
                return
            except (OSError, ValueError):
                self.close()
                if name == choices[-1]:
                    raise

    def spawn(self, argv, env, *, cwd=None, pass_fds=()):
        return self.launcher(
            argv, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, cwd=cwd, pass_fds=pass_fds,
        )

    def display_socket(self):
        return X11_SOCKETS / ("X" + self.desktop_env["DISPLAY"].removeprefix(":"))

    def open_x11(self):
        if not self.display_socket().is_socket():
            return None
        x11 = X11Display(self.desktop_env["DISPLAY"], self.env)
        try:
            x11.request("check")
        except OSError:
            return None
        return x11

    def start_kwin(self, env):
        folder = self.folder
        runtime_dir = folder / "run"
        config_dir = folder / "cfg"
        runtime_dir.mkdir(mode=0o700)
        config_dir.mkdir(mode=0o700)
        write_temporary(config_dir / "kwinrc", "[Xwayland]\nXwaylandEisNoPrompt=true\n")
        bus_path = runtime_dir / "bus"
        address = f"unix:path={bus_path}"
        bus_config = folder / "dbus.conf"
        write_temporary(
            bus_config,
            '<?xml version="1.0"?><busconfig><type>session</type>'
            f'<listen>{escape(address)}</listen><policy context="default">'
            '<allow own="*"/><allow send_destination="*"/><allow receive_sender="*"/>'
            '</policy></busconfig>',
        )
        self.bus = self.spawn(["dbus-daemon", "--nofork", f"--config-file={bus_config}"], env)
        wait_for(self.bus, bus_path.is_socket, "The virtual desktop D-Bus")
        # KWin allocates and owns the X11 socket. Its startup app reports the
        # chosen display once Xwayland is ready, without guessing a display id.
        display_file = folder / "display"
        startup = folder / "report-display"
        write_temporary(
            startup,
            '#!/bin/sh\nprintf "%s\\n" "$DISPLAY" "${XAUTHORITY:-}" > "$ZERO_VIRTUAL_DISPLAY_FILE"\n',
            permissions=0o700,
        )
        self.env = {
            **env, "XDG_RUNTIME_DIR": str(runtime_dir), "XDG_CONFIG_HOME": str(config_dir),
            "XDG_CACHE_HOME": str(folder / "cache"), "XDG_STATE_HOME": str(folder / "state"),
            "XDG_DATA_HOME": str(folder / "data"), "DBUS_SESSION_BUS_ADDRESS": address,
            "XDG_SESSION_TYPE": "wayland", "ZERO_VIRTUAL_DISPLAY_FILE": str(display_file),
        }
        self.compositor = self.spawn([
            "kwin_wayland", "--virtual", "--width", str(self.width), "--height", str(self.height),
            "--xwayland", "--no-lockscreen", "--no-global-shortcuts", "--no-kactivities",
            "--socket", WAYLAND_SOCKET, str(startup),
        ], self.env)

        def display_ready():
            try:
                value = display_file.read_text().split("\n")
            except FileNotFoundError:
                return None
            if len(value) >= 3 and re.fullmatch(r":[0-9]+", value[0]):
                return value[:2]
            return None

        display, authority = wait_for(self.compositor, display_ready, "The virtual KWin desktop")
        self.desktop_env = {
            "XDG_RUNTIME_DIR": str(runtime_dir), "WAYLAND_DISPLAY": WAYLAND_SOCKET,
            "DISPLAY": display, "XDG_SESSION_TYPE": "wayland",
        }
        if authority:
            self.desktop_env["XAUTHORITY"] = authority
        self.env.update(self.desktop_env)
        self.kwin = KWin(address)

    def start_xvfb(self, env):
        read_fd, write_fd = os.pipe()
        try:
            os.set_blocking(read_fd, False)
            try:
                self.compositor = self.spawn([
                    "Xvfb", "-displayfd", str(write_fd), "-screen", "0",
                    f"{self.width}x{self.height}x24", "-nolisten", "tcp",
                ], env, pass_fds=(write_fd,))
            finally:
                os.close(write_fd)
            data = bytearray()

            def display_ready():
                try:
                    data.extend(os.read(read_fd, 32))
                except BlockingIOError:
                    return None
                if data.endswith(b"\n") and data.strip().isdigit():
                    return ":" + data.strip().decode("ascii")
                return None

            display = wait_for(self.compositor, display_ready, "Xvfb")
        finally:
            os.close(read_fd)
        self.desktop_env = {"DISPLAY": display, "XDG_SESSION_TYPE": "x11"}
        self.env = {**env, **self.desktop_env}

    def close(self):
        stop_process_tree(self.compositor, self.bus, *self.apps, desktop_folder=self.folder)
        self.apps.clear()
        self.x11 = None
        self.compositor = None
        self.bus = None
        if self.folder is not None:
            shutil.rmtree(self.folder, ignore_errors=True)
            self.folder = None
        self.env = self.desktop_env = self.kwin = None

    def list_windows(self):
        return self.kwin.list_windows() if self.kwin is not None else self.x11.list_windows()

    def occlusion_windows(self):
        backend = self.kwin if self.kwin is not None else self.x11
        return backend.occlusion_windows()

    def pointer_position(self):
        backend = self.kwin if self.kwin is not None else self.x11
        return backend.pointer_position()

    def window_state(self):
        backend = self.kwin if self.kwin is not None else self.x11
        return backend.window_state()

    def focus_window(self, window_id):
        if self.kwin is not None:
            return self.kwin.focus_window(window_id)
        return self.x11.focus_window(window_id)

    def bounds(self):
        return Bounds(0, 0, self.width, self.height)

    def capture_raw(self, scope, *, window_id=None):
        if self.kwin is not None:
            screen = scope == "screen"
            return RawCapture(spectacle_capture(self.env, screen=screen),
                              Bounds(0, 0, self.width, self.height))
        return self.x11.capture(screen=scope == "screen", window_id=window_id)

    def input(self, *, expected_bounds=None):
        if expected_bounds is not None and self.bounds() != expected_bounds:
            raise DisplayGeometryChanged()
        return self.x11

    def launch(self, command, *, sandbox):
        argv = shlex.split(command)
        if not argv:
            raise ValueError("A virtual desktop launch needs a command.")
        env = display_env(sandbox.env())
        env.update(self.desktop_env)
        if self.folder is not None:
            env[VIRTUAL_DESKTOP] = str(self.folder)
        displays = [X11_SOCKETS]
        sockets = [self.display_socket()]
        if self.kwin is not None:
            runtime = Path(self.desktop_env["XDG_RUNTIME_DIR"])
            displays.append(runtime)
            sockets.append(runtime / WAYLAND_SOCKET)
            if authority := self.desktop_env.get("XAUTHORITY"):
                sockets.append(Path(authority))
        spec = sandbox.prepare(
            argv, env=env, display_folders=displays, extra_readable=sockets,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        self.apps = [process for process in self.apps if process.poll() is None]
        process = SPAWNER.pool.submit(sandbox.spawn, spec).result()
        self.apps.append(process)
        return process.pid


class LiveDesktop(LinuxDesktop):
    def __init__(self, *, environment=None, windows=None, transport=None, capture=None,
                 transport_factory=None):
        names = ("HOME", "PATH", "LANG", "USER", "XDG_SESSION_TYPE", *POINTERS)
        self.env = ({name: os.environ[name] for name in names if name in os.environ}
                    if environment is None else dict(environment))
        self.wayland = is_wayland_env(self.env)
        self.windows = windows
        self.transport = transport
        self.transport_factory = self.open_uinput if transport_factory is None else transport_factory
        self.capture = capture
        self.x11 = None

    @classmethod
    def is_available(cls):
        return any(live_choices(os.environ)) or bool(os.environ.get("WAYLAND_DISPLAY"))

    def start(self):
        if self.windows is None:
            if self.wayland:
                self.windows = KWin(session_bus(self.env))
            else:
                self.x11 = X11Display(self.env.get("DISPLAY"), self.capture_env())
                self.windows = self.x11

    def close(self):
        if self.transport is not None:
            self.transport.close()
            self.transport = None
        if self.x11 is not None:
            self.windows = self.x11 = None

    def list_windows(self):
        return self.windows.list_windows()

    def occlusion_windows(self):
        return getattr(self.windows, "occlusion_windows", super().occlusion_windows)()

    def pointer_position(self):
        return getattr(self.windows, "pointer_position", super().pointer_position)()

    def window_state(self):
        return getattr(self.windows, "window_state", super().window_state)()

    def focus_window(self, window_id):
        return self.windows.focus_window(window_id)

    def bounds(self):
        return self.windows.bounds()

    def capture_env(self):
        return {**display_env(self.env),
                **{name: self.env[name] for name in POINTERS if name in self.env}}

    def capture_raw(self, scope, *, window_id=None):
        if self.capture is not None:
            return self.capture(scope, window_id=window_id)
        if self.x11 is not None:
            return self.x11.capture(screen=scope == "screen", window_id=window_id)
        env = self.capture_env()
        screen = scope == "screen"
        if isinstance(self.windows, KWin) and self.windows.is_available():
            bounds = self.windows.bounds(screen=screen)
            if shutil.which("spectacle"):
                return RawCapture(spectacle_capture(env, screen=screen), bounds)
            if binary := shutil.which("grim"):
                area = f"{bounds.x},{bounds.y} {bounds.width}x{bounds.height}"
                return RawCapture(capture_png(binary, ["-g", area], env), bounds)
        if binary := shutil.which("grim"):
            from PIL import Image

            png = capture_png(binary, ["-s", "1"], env)
            with Image.open(io.BytesIO(png)) as picture:
                return RawCapture(png, Bounds(0, 0, picture.width, picture.height))
        raise OSError("Live capture is unavailable on this desktop.")

    @staticmethod
    def open_uinput(bounds):
        if not os.access(INPUT_DEVICE, os.W_OK):
            raise OSError("Live Wayland input needs writable access to /dev/uinput.")
        return UInput(bounds)

    def input(self, *, expected_bounds=None):
        if self.x11 is not None and expected_bounds is None:
            return self.x11
        bounds = self.bounds()
        if expected_bounds is not None and bounds != expected_bounds:
            raise DisplayGeometryChanged()
        if self.x11 is not None:
            return self.x11
        if self.transport is not None and self.transport.bounds != bounds:
            self.transport.close()
            self.transport = None
        if self.transport is None:
            self.transport = self.transport_factory(bounds)
        return self.transport

    def launch(self, command, *, sandbox):
        raise ValueError("GUI apps launch on the virtual desktop.")
