"""Lazy computer sessions, exclusive operations and the shared capture pause."""

import hashlib
import json
import subprocess
import tempfile
import threading
import time
from contextlib import contextmanager, nullcontext
from dataclasses import asdict, dataclass, replace
from pathlib import Path

import paths
from components.attachments.entries import make_attachment_entry
from components.attachments.store import AttachmentError, valid_session_id
from components.computer_use.browser import DEFAULT_SNAPSHOT_LIMIT, Browser
from components.sandbox.sandbox import harness_free_env
from operating_system import native
from operating_system.display import DisplayGeometryChanged
from operating_system.display_lock import PAUSED, DisplayLock, DisplayReserved
from components.computer_use.framing import Bounds, CaptureFrame, FrameDeduplicator, frame_capture, preview_frame
from components.computer_use.network import NETWORK_OFF, NetworkError
from operating_system.browser_profiles import stop_profile_process, uses_profile
from components.permissions.modes import MODES, NETWORKS
from core.tools import Result

LIVE_SIGN_IN_REQUIRED = "Private sign-in requires surface='live' on desktop (or use browser pause_for_sign_in)."
UNCHANGED = "Screen unchanged since previous capture."
REAP_INTERVAL_SECONDS = 1
REAP_RETRY_SECONDS = 5
MODE_PRIVILEGE = {mode: rank for rank, mode in enumerate(MODES)}
NETWORK_PRIVILEGE = {network: rank for rank, network in enumerate(NETWORKS)}
POINTER_COORDINATES = {
    "click": ("coordinate",),
    "double_click": ("coordinate",),
    "right_click": ("coordinate",),
    "drag": ("from_coordinate", "to_coordinate"),
    "scroll": ("coordinate",),
}


def snapshot_result(snapshot, tabs=None):
    lines = [f"{snapshot['title'] or 'Page'} — {snapshot['url']}",
             f"snapshot_id={snapshot['snapshot_id']}"]
    if snapshot["visible_text"]:
        lines.append(snapshot["visible_text"])
    for item in snapshot["elements"]:
        line = f"[{item['ref']}] {item['role']} {json.dumps(item['name'], ensure_ascii=False)}"
        if "value" in item:
            line += f" value={json.dumps(item['value'], ensure_ascii=False)}"
        if item.get("disabled"):
            line += " (disabled)"
        lines.append(line)
    shown, total = len(snapshot["elements"]), snapshot["element_count"]
    if shown < total:
        lines.append(f"Showing {shown} of {total} interactive elements; narrow with selector or raise snapshot_limit.")
    if tabs is not None:
        snapshot = {**snapshot, "tabs": tabs}
        for tab in tabs:
            active = " (active)" if tab["active"] else ""
            lines.append(f"Tab {tab['index']}{active}: {tab['title']} — {tab['url']}")
    return Result("\n".join(lines), fields=snapshot)


def window_bounds(window):
    return Bounds(window["x"], window["y"], window["width"], window["height"])


def is_obscured(window, stacking, points=()):
    bounds = window_bounds(window)
    index = next((index for index, other in enumerate(stacking) if other["id"] == window["id"]), None)
    if index is None:
        return True
    # Reparenting X11 window managers report outer frame bounds in stacking
    # and inner client bounds in list_windows; the frame must enclose the client.
    if not window_bounds(stacking[index]).encloses(bounds):
        return True
    above = (window_bounds(other) for other in stacking[index + 1:])
    return any(higher.overlaps(bounds) or any(higher.contains(*point) for point in points)
               for higher in above)


def window_text(windows):
    if not windows:
        return "No windows are open."
    lines = []
    for window in windows:
        active = " (active)" if window.get("active") else ""
        lines.append(f"{window['id']} {window['app']} {window['title']!r}{active}")
    return "\n".join(lines)


def choose_window(windows, args):
    if "window_id" in args:
        matches = [window for window in windows if window["id"] == args["window_id"]]
    else:
        title = args.get("title", "").casefold()
        app = args.get("app", "").casefold()
        matches = [window for window in windows
                   if title in window["title"].casefold() and app in window["app"].casefold()]
    if len(matches) != 1:
        raise ValueError("No window matches the request." if not matches
                         else "Several windows match. Use a window_id from list_windows.")
    return matches[0]


@dataclass(frozen=True)
class SignInPause:
    surface: str
    url: str | None
    visible_pid: int | None = None

    @property
    def uses_physical_display(self):
        return self.surface != "virtual"


class WindowChanged(ValueError):
    def __init__(self, reason, remedy="Capture again before sending pointer input."):
        super().__init__(f"{reason} {remedy}")


class PointerOutsideWindow(WindowChanged):
    pass


@dataclass(frozen=True, slots=True)
class DesktopCapture:
    frame: CaptureFrame
    expected_bounds: Bounds
    window_id: str | None = None
    window_bounds: Bounds | None = None

    def check_window(self, desktop, *, points=(), need_pointer=False):
        try:
            state = desktop.window_state()
        except (OSError, subprocess.SubprocessError) as error:
            raise WindowChanged("The captured window could not be checked.") from error
        windows = state["windows"]
        stacking = state["stacking"]
        pointer = state.get("pointer")
        current = next((window for window in windows if window["id"] == self.window_id), None)
        if current is None:
            raise WindowChanged("The captured window is no longer visible.")
        if window_bounds(current) != self.window_bounds:
            raise WindowChanged("The captured window moved or resized.")
        if current.get("active") is not True:
            raise WindowChanged("The captured window is no longer active.")
        if is_obscured(current, stacking, points):
            raise WindowChanged("The captured window is obscured by another window.")
        if need_pointer:
            if pointer is None or not self.window_bounds.contains(*pointer):
                raise PointerOutsideWindow(
                    "The pointer could not be confirmed inside the captured window.",
                    "Pass a coordinate inside the captured window to scroll.",
                )
            if is_obscured(current, stacking, (pointer,)):
                raise WindowChanged("The captured window is obscured by another window.")
            return pointer
        return None


@dataclass(frozen=True)
class WorkerAuthority:
    mode: str
    network: str
    workspace: Path | None
    outside_sandbox: bool = False

    def exceeds(self, current, surface):
        if NETWORK_PRIVILEGE[self.network] > NETWORK_PRIVILEGE[current.network]:
            return True
        if surface == "browser":
            return False
        return (MODE_PRIVILEGE[self.mode] > MODE_PRIVILEGE[current.mode]
                or self.workspace != current.workspace
                or (self.outside_sandbox and current.mode not in ("workspace", "full")))


class ComputerSession:
    def __init__(self):
        self.browser = None
        self.desktops = {}
        self.frames = {}
        self.deduplicator = FrameDeduplicator()
        self.pause = None
        self.resume_url = None
        self.operation = None
        self.expires_at = {}
        self.idle_minutes = 0
        self.viewport = None
        self.authorities = {}

    def close(self, surface, *, include_live=False):
        was_open = False
        if surface in ("browser", "all") and self.browser is not None:
            was_open = self.browser.process is not None
            self.browser.close()
            self.expires_at.pop("browser", None)
            self.authorities.pop("browser", None)
        surfaces = ("virtual", "live") if include_live else ("virtual",)
        for name in surfaces if surface == "all" else (surface,):
            backend = self.desktops.get(name)
            if backend is not None:
                backend.close()
                self.desktops.pop(name, None)
                self.frames.pop(name, None)
                self.expires_at.pop(name, None)
                self.authorities.pop(name, None)
                was_open = True
        if was_open:
            self.deduplicator = FrameDeduplicator()
        return was_open


class ComputerUse:
    def __init__(self, root, *, browser_factory=Browser, desktop_factory=None, lock_dir=None):
        self.root = root
        self.browser_factory = browser_factory
        self.desktop_factory = desktop_factory or self.make_desktop
        self.sessions = {}
        self.display_lock = DisplayLock(lock_dir=lock_dir)
        self.pause_lock = threading.Lock()
        self.display_pauses = set()
        self.cleanup_blocks = {}
        self.sign_in_lease = None
        self.lock = threading.Lock()
        self.wake = threading.Event()
        self.stopping = False
        self.reaper = None

    @staticmethod
    def make_desktop(surface, viewport):
        desktop = native("desktop")
        env = harness_free_env()
        if surface == "virtual":
            if not desktop.virtual_choices():
                raise OSError("A virtual desktop is unavailable on this host.")
            return desktop.VirtualDesktop(*viewport, environment=env)
        return desktop.LiveDesktop(environment=env)

    @property
    def directory(self):
        return self.root() if callable(self.root) else self.root

    def profile(self, sid):
        return self.directory / "browser" / sid

    def pause_path(self, sid):
        return self.directory / "pauses" / f"{sid}.json"

    @contextmanager
    def operation(self, sid, *, create=True, check_pause=False, live=False, wait=True):
        # The reservation serializes one session's operations. Other sessions
        # and status reads need only the short map lock.
        session = None
        while True:
            with self.lock:
                if self.stopping and create:
                    raise ValueError("Computer use is shutting down.")
                session = self.sessions.get(sid)
                if session is None and create:
                    session = self.sessions[sid] = ComputerSession()
                if session is None:
                    break
                if check_pause and session.pause is not None:
                    raise ValueError(PAUSED)
                pending = session.operation
                if pending is None:
                    session.operation = threading.Event()
                    break
                if not wait:
                    session = None
                    break
            if live and self.is_display_reserved():
                raise ValueError(PAUSED)
            pending.wait()
        try:
            if live and self.has_cleanup_block():
                raise ValueError(PAUSED)
            with self.display_lock.live_operation() if live and session is not None else nullcontext():
                yield session
        finally:
            if session is not None:
                with self.lock:
                    session.operation.set()
                    session.operation = None

    def preview(self, sid, surface, size):
        """Sample an existing isolated worker without extending its idle timer."""
        if surface not in ("browser", "virtual"):
            raise ValueError("Choose an isolated browser or virtual desktop.")
        with self.operation(sid, create=False, check_pause=True, wait=False) as session:
            if session is None:
                return None
            if surface == "browser":
                browser = session.browser
                if browser is None or browser.process is None or browser.process.poll() is not None:
                    return None
                data = browser.preview()
            else:
                desktop = session.desktops.get("virtual")
                if desktop is None:
                    return None
                data = desktop.capture_raw("screen").png
        return preview_frame(data, size)

    def focus_sign_in(self, sid, session):
        """Activate the private Chrome window without connecting to its contents."""
        pause = session.pause if session else None
        if not pause or pause.surface != "browser" or not pause.visible_pid:
            return False
        process = session.browser.visible_process if session.browser else None
        desktop = self.desktop_factory("live", None)
        try:
            desktop.start()
            # The prompt can be answered as soon as Chrome starts, before the
            # compositor maps its window. Keep checking ownership while it opens.
            deadline = time.monotonic() + 2
            while True:
                if process is None:
                    if not uses_profile(pause.visible_pid, self.profile(sid)):
                        return False
                elif process.pid != pause.visible_pid or process.poll() is not None:
                    return False
                for window in reversed(desktop.list_windows()):
                    if window.get("pid") == pause.visible_pid:
                        return desktop.focus_window(window["id"])
                if time.monotonic() >= deadline:
                    return False
                time.sleep(0.05)
        finally:
            desktop.close()

    def is_paused(self, sid):
        with self.lock:
            session = self.sessions.get(sid)
            return session is not None and session.pause is not None

    def has_cleanup_block(self):
        with self.lock:
            return bool(self.cleanup_blocks)

    def is_display_reserved(self):
        return self.has_cleanup_block() or self.display_lock.is_reserved()

    def browser_for(self, sid, session, limits, network):
        if network != "on":
            raise NetworkError(NETWORK_OFF)
        if session.browser is None:
            session.browser = self.browser_factory(self.profile(sid))
            if session.resume_url is not None:
                session.browser.last_url = session.resume_url
                session.resume_url = None
        viewport = (limits["computer_viewport_width"], limits["computer_viewport_height"])
        session.browser.configure(network, viewport)
        return session.browser

    def begin_sign_in_pause(self, sid, *, surface="virtual", url, instructions, limits, network, mode):
        if surface not in ("browser", "live"):
            raise ValueError(LIVE_SIGN_IN_REQUIRED)
        with self.operation(sid, check_pause=True) as session:
            pause = SignInPause(surface, url)
            try:
                self.reserve_pause(sid, session, pause)
                session.idle_minutes = limits["computer_idle_minutes"]
                browser = None
                if surface == "browser":
                    browser = self.browser_for(sid, session, limits, network)
                    url = browser.sign_in_url(url)
                session.close("browser")
                pause = replace(pause, url=url)
                self.write_pause(sid, session, pause)
                status = "" if browser is None else browser.open_visible(
                    url, record_pid=lambda pid: self.write_pause(sid, session, replace(pause, visible_pid=pid)),
                )
            except BaseException:
                if session.pause is not None:
                    self.finish_pause(sid, session)
                raise
        prompt = instructions or "Sign in privately, then choose Done signing in or Cancel."
        if status:
            prompt = f"{prompt}\n\n{status}"
        return url, prompt

    def reserve_pause(self, sid, session, pause, *, recovering=False):
        if pause.uses_physical_display:
            if not self.pause_lock.acquire(blocking=recovering):
                raise DisplayReserved()
            try:
                if self.sign_in_lease is not None or self.has_cleanup_block() or (recovering and self.is_display_reserved()):
                    raise DisplayReserved()
                self.sign_in_lease = self.display_lock.acquire_sign_in()
                self.display_pauses.add(sid)
            finally:
                self.pause_lock.release()
        self.park_pause(session, pause)

    def park_pause(self, session, pause):
        with self.lock:
            session.pause = pause
            session.expires_at.clear()

    def write_pause(self, sid, session, pause):
        paths.write_whole(self.pause_path(sid), json.dumps(asdict(pause)), mode=0o600)
        with self.lock:
            session.pause = pause

    def persisted_pauses(self):
        for path in (self.directory / "pauses").glob("*.json"):
            if valid_session_id(path.stem):
                try:
                    yield path.stem, SignInPause(**json.loads(path.read_text(encoding="utf-8")))
                except FileNotFoundError:
                    continue

    def restore_pause(self, sid, surface, url, *, barrier=None):
        pause = barrier if barrier is not None else SignInPause(surface, url)
        with self.operation(sid) as session:
            try:
                self.reserve_pause(sid, session, pause, recovering=True)
            except DisplayReserved:
                # Another home owns the physical display; leave cleanup to the caller
                # after the contended ask is cancelled so a cleanup error never leaves it open.
                return False
            if pause.surface == "browser":
                session.resume_url = pause.url
            return True

    def _hold_cleanup_block(self, sid):
        with self.lock:
            if sid in self.cleanup_blocks and self.cleanup_blocks[sid] is not None:
                return
        lease = None
        try:
            lease = self.display_lock.acquire_cleanup_block()
        except OSError:
            lease = None
        with self.lock:
            if sid in self.cleanup_blocks and self.cleanup_blocks[sid] is not None:
                if lease is not None:
                    self.display_lock.release_cleanup_block(lease)
                return
            self.cleanup_blocks[sid] = lease

    def _clear_cleanup_block(self, sid):
        with self.lock:
            lease = self.cleanup_blocks.pop(sid, None)
        if lease is not None:
            self.display_lock.release_cleanup_block(lease)

    def _release_cleanup_blocks(self):
        with self.lock:
            leases = [lease for lease in self.cleanup_blocks.values() if lease is not None]
            self.cleanup_blocks.clear()
        for lease in leases:
            self.display_lock.release_cleanup_block(lease)

    def cleanup_stale_barrier(self, sid, barrier):
        try:
            self.discard_barrier(sid, barrier)
        except (OSError, TimeoutError):
            # Retain the durable barrier file and publish a shared block until confirmed closed.
            self._hold_cleanup_block(sid)
            return False
        return True

    def close_sign_in_window(self, sid, session, *, preserve_session=False):
        if session is None or session.pause is None:
            return
        if session.browser is not None and session.browser.visible_process is not None:
            session.browser.close_visible(preserve_session=preserve_session)
        elif session.pause.visible_pid is not None:
            stop_profile_process(session.pause.visible_pid, self.profile(sid))
        with self.lock:
            session.pause = replace(session.pause, visible_pid=None)

    def discard_barrier(self, sid, barrier=None):
        if barrier is not None and barrier.visible_pid is not None:
            stop_profile_process(barrier.visible_pid, self.profile(sid))
        path = self.pause_path(sid)
        try:
            path.unlink()
        except FileNotFoundError:
            self._clear_cleanup_block(sid)
            return
        paths.sync_folder(path.parent)
        self._clear_cleanup_block(sid)

    def release_display(self):
        if self.sign_in_lease is not None:
            lease, self.sign_in_lease = self.sign_in_lease, None
            self.display_lock.release_sign_in(lease)

    def release_pause(self, sid, session):
        with self.lock:
            session.pause = None
        with self.pause_lock:
            if sid in self.display_pauses:
                self.display_pauses.remove(sid)
                if not self.display_pauses:
                    self.release_display()

    def finish_pause(self, sid, session):
        self.close_sign_in_window(sid, session)
        self.discard_barrier(sid)
        if session is not None:
            self.release_pause(sid, session)
            browser = session.browser
            if browser is not None and (browser.process is not None or browser.cdp is not None):
                self.arm_idle(session, "browser")
            if "virtual" in session.desktops:
                self.arm_idle(session, "virtual")

    def clear_pause(self, sid):
        with self.operation(sid, create=False) as session:
            if session is None:
                self.discard_barrier(sid)
            elif session.pause is not None:
                self.finish_pause(sid, session)

    discard_pause = clear_pause

    def touch(self, session, surface, limits):
        session.idle_minutes = limits["computer_idle_minutes"]
        self.arm_idle(session, surface)

    def arm_idle(self, session, surface):
        if session.idle_minutes <= 0 or session.pause is not None:
            session.expires_at.pop(surface, None)
            return
        session.expires_at[surface] = time.monotonic() + session.idle_minutes * 60
        with self.lock:
            if self.reaper is None and not self.stopping:
                self.reaper = threading.Thread(
                    target=self.reap, name="computer-idle-reaper", daemon=True,
                )
                self.reaper.start()
        self.wake.set()

    def reap(self):
        try:
            while True:
                self.wake.wait(REAP_INTERVAL_SECONDS)
                self.wake.clear()
                with self.lock:
                    if self.stopping:
                        return
                    sessions = list(self.sessions.items())
                for sid, session in sessions:
                    with self.lock:
                        if (session.operation is not None or session.pause is not None
                                or self.sessions.get(sid) is not session):
                            continue
                        now = time.monotonic()
                        due = [surface for surface, deadline in session.expires_at.items()
                               if deadline <= now]
                        if not due:
                            continue
                        session.operation = threading.Event()
                    try:
                        for surface in due:
                            try:
                                session.close(surface)
                            except (OSError, subprocess.SubprocessError):
                                session.expires_at[surface] = time.monotonic() + REAP_RETRY_SECONDS
                    finally:
                        with self.lock:
                            session.operation.set()
                            session.operation = None
        finally:
            with self.lock:
                if self.reaper is threading.current_thread():
                    self.reaper = None

    def close(self, sid=None, surface="all", *, include_sign_in=False, include_live=False):
        with self.lock:
            sids = [sid] if sid is not None else list(self.sessions)
        closed = []
        for sid in sids:
            with self.operation(sid, create=False) as session:
                if include_sign_in:
                    self.close_sign_in_window(sid, session)
                if session is not None and session.close(
                    surface, include_live=include_live,
                ):
                    closed.append(sid)
        return closed

    def delete(self, sid):
        with self.operation(sid, create=False) as session:
            if session is not None:
                session.close("all", include_live=True)
            self.finish_pause(sid, session)
            if session is not None:
                with self.lock:
                    self.sessions.pop(sid, None)

    def reconcile(self, sid, *, mode, network, workspace):
        current = WorkerAuthority(mode, network, workspace)
        with self.lock:
            session = self.sessions.get(sid)
            if session is None or not any(
                previous.exceeds(current, surface) for surface, previous in session.authorities.copy().items()
            ):
                return
        with self.operation(sid, create=False) as session:
            if session is not None:
                self.retire_workers(session, current)

    @staticmethod
    def retire_workers(session, current):
        for surface, previous in tuple(session.authorities.items()):
            if previous.exceeds(current, surface):
                session.close(surface)

    def shutdown(self):
        with self.lock:
            self.stopping = True
            reaper = self.reaper
        self.wake.set()
        try:
            self.close(include_sign_in=True, include_live=True)
            with self.pause_lock:
                self.display_pauses.clear()
                self.release_display()
            self._release_cleanup_blocks()
        finally:
            if reaper is not None:
                reaper.join()

    def status(self, sid=None):
        with self.lock:
            sessions = [(name, session) for name, session in self.sessions.items()
                        if sid is None or sid == name]
            paused = [name for name, session in sessions if session.pause is not None]
        rows = []
        for name, session in sessions:
            browser = session.browser
            headless = browser.process if browser is not None else None
            sign_in = browser.visible_process if browser is not None else None
            isolated = headless is not None and headless.poll() is None
            pause = session.pause
            visible = (sign_in.poll() is None if sign_in is not None else
                       pause is not None and uses_profile(pause.visible_pid, self.profile(name)))
            virtual = "virtual" in session.desktops
            if isolated or visible or virtual or name in paused:
                rows.append({"session": name, "browser": isolated, "virtual": virtual,
                             "visible_sign_in": visible})
        return rows, paused

    def browser_action(self, sid, args, *, limits, network, mode, attachments, workspace=None):
        action = args["action"]
        if action == "close":
            self.close(sid, "browser")
            return Result("The isolated browser is closed.")
        with self.operation(sid, check_pause=True) as session:
            current = WorkerAuthority(mode, network, workspace)
            self.retire_workers(session, current)
            browser = self.browser_for(sid, session, limits, network)
            if action == "open":
                url = args["url"]
                browser.policy.check_url(url)
            browser.start(restore=action != "open")
            session.authorities["browser"] = current
            try:
                if action == "screenshot":
                    previous = browser.capture
                    try:
                        captured = browser.screenshot(args)
                        return self.deliver(sid, session, "browser", captured, args, limits, attachments)
                    except BaseException:
                        browser.capture = previous
                        raise
                tabs = None
                if action == "open":
                    browser.navigate(url)
                elif action == "click":
                    browser.click(args)
                elif action == "type":
                    browser.type_text(args)
                elif action == "press":
                    browser.press(args["key"])
                elif action == "scroll":
                    browser.scroll(args.get("direction", "down"), args.get("amount", 500))
                elif action == "back":
                    browser.back()
                elif action == "tabs":
                    tabs = browser.tab_action(args.get("tab_action", "list"), args.get("tab_index"))
                snapshot = browser.snapshot(
                    selector=args.get("selector"), limit=args.get("snapshot_limit", DEFAULT_SNAPSHOT_LIMIT),
                )
                return snapshot_result(snapshot, tabs)
            finally:
                self.touch(session, "browser", limits)

    def desktop_action(self, sid, args, *, limits, sandbox, outside, attachments, mode, network):
        action = args["action"]
        surface = args.get("surface", "virtual")
        closing = action == "close"
        with self.operation(sid, create=not closing, check_pause=not closing, live=surface == "live") as session:
            if closing:
                if session is not None:
                    session.close(surface)
                return Result("The desktop controller is closed.")
            current = WorkerAuthority(mode, network, sandbox.workspace if sandbox is not None else None)
            self.retire_workers(session, current)
            viewport = (limits["computer_viewport_width"], limits["computer_viewport_height"])
            if surface == "virtual" and session.viewport != viewport:
                session.close("virtual")
                session.viewport = viewport
            desktop = session.desktops.get(surface)
            if desktop is None:
                desktop = self.desktop_factory(surface, viewport)
                try:
                    desktop.start()
                except BaseException:
                    desktop.close()
                    raise
                session.desktops[surface] = desktop
                if surface == "virtual":
                    session.authorities[surface] = current
            else:
                desktop.start()
            try:
                leaves_sandbox = args.get("outside_sandbox") and outside is not None
                answer = self.desktop_result(sid, session, desktop, surface, args, limits,
                                             outside if leaves_sandbox else sandbox, attachments)
                if action == "launch":
                    previous = session.authorities[surface]
                    session.authorities[surface] = replace(
                        current, outside_sandbox=bool(leaves_sandbox or previous.outside_sandbox),
                    )
                return answer
            finally:
                if surface == "virtual":
                    self.touch(session, surface, limits)

    def desktop_result(self, sid, session, desktop, surface, args, limits, sandbox, attachments):
        action = args["action"]
        if action == "launch":
            pid = desktop.launch(args["command"], sandbox=sandbox)
            return Result(f"Launched the app on the virtual desktop (PID {pid}).", fields={"pid": pid})
        if action in ("list_windows", "focus_window", "capture"):
            stacking = None
            try:
                if action == "capture":
                    state = desktop.window_state()
                    windows = state["windows"]
                    stacking = state["stacking"]
                else:
                    windows = desktop.list_windows()
            except OSError:
                if action != "capture" or "window_id" in args or args.get("scope") == "window":
                    raise
                windows = []
                stacking = []
            if action == "list_windows":
                return Result(window_text(windows), fields={"windows": windows})
            if action == "focus_window":
                window = choose_window(windows, args)
                if not desktop.focus_window(window["id"]):
                    raise ValueError("The window could not be focused.")
                return Result(f"Focused {window['title']!r}.", fields={"window": window})
            window_id = args.get("window_id")
            window = next((item for item in windows
                           if (item["id"] == window_id if window_id is not None else item.get("active"))), None)
            scope = args.get("scope", "window" if window is not None or window_id is not None else "screen")
            crop = None
            target_window_id = None
            if scope == "window":
                if window is None:
                    if window_id is not None:
                        raise ValueError("The target window is no longer visible. List windows and select it again.")
                    raise ValueError("No active window is available for window capture.")
                if is_obscured(window, stacking if stacking is not None else windows):
                    raise ValueError("The target window is obscured by another window. Focus it before capturing.")
                crop, target_window_id = window_bounds(window), window["id"]
            elif scope == "region":
                crop = Bounds(*args["region"])
            try:
                display_bounds = desktop.bounds()
            except OSError:
                display_bounds = None
            if target_window_id is None:
                raw = desktop.capture_raw(scope)
            else:
                raw = desktop.capture_raw(scope, window_id=target_window_id)
            native, delivered, frame = frame_capture(raw, scope, args.get("detail", "standard"), crop=crop)
            key = (surface, target_window_id, frame.origin_x, frame.origin_y, frame.logical_width, frame.logical_height)
            result = self.deliver(sid, session, "desktop", (key, native, delivered, frame), args,
                                  limits, attachments, windows=windows)
            session.frames[surface] = DesktopCapture(
                frame, display_bounds if display_bounds is not None else raw.bounds,
                window_id=target_window_id, window_bounds=crop if target_window_id is not None else None,
            )
            return result

        capture = frame = expected_bounds = None
        coordinate_names = POINTER_COORDINATES.get(action, ())
        if coordinate_names and surface in session.frames:
            capture = session.frames[surface]
            if capture is None:
                raise DisplayGeometryChanged()
            frame, expected_bounds = capture.frame, capture.expected_bounds

        def coordinate(name):
            point = args.get(name)
            if point is None:
                return None
            return frame.to_display(*point) if frame is not None else tuple(point)

        points = tuple(coordinate(name) for name in coordinate_names)
        scroll_point = points[0] if action == "scroll" else None
        if capture is not None and capture.window_id is not None:
            try:
                verified_pointer = capture.check_window(
                    desktop,
                    points=tuple(point for point in points if point is not None),
                    need_pointer=(action == "scroll" and scroll_point is None),
                )
            except PointerOutsideWindow:
                raise
            except WindowChanged:
                session.frames[surface] = None
                raise
            if action == "scroll" and scroll_point is None:
                scroll_point = verified_pointer
        try:
            if action in ("click", "double_click", "right_click"):
                getattr(desktop, action)(*points, expected_bounds=expected_bounds)
            elif action == "drag":
                desktop.drag(*points, expected_bounds=expected_bounds)
            elif action == "scroll":
                desktop.scroll(args.get("direction", "down"), args.get("amount", 3), scroll_point,
                               expected_bounds=expected_bounds)
            elif action == "type":
                desktop.type_text(args["text"])
            else:
                desktop.press_key(args["key"])
        except DisplayGeometryChanged:
            session.frames[surface] = None
            raise
        return Result("Desktop input sent.")

    def deliver(self, sid, session, name, captured, args, limits, attachments, *, windows=None):
        key, raw, png, frame = captured
        fields = {"frame": frame.fields()}
        text = f"{frame.scope} capture, {frame.image_width}×{frame.image_height} pixels ({frame.detail})."
        if windows is not None:
            fields["windows"] = windows
            text += "\n" + window_text(windows)
        if session.deduplicator.omit((name, key), frame.scope, frame.detail, raw, fresh=args.get("fresh", False)):
            return Result(text + "\n" + UNCHANGED, fields=fields)
        try:
            entry = self.save_capture(sid, name + ".png", png, frame, limits, attachments)
        except (OSError, ValueError, AttachmentError):
            session.deduplicator = FrameDeduplicator()
            raise
        return Result(text, fields=fields, entries=(entry,))

    def save_capture(self, sid, name, png, frame, limits, attachments):
        if attachments is not None:
            with tempfile.TemporaryDirectory(prefix="zero-computer-attachment-") as tmp:
                path = Path(tmp) / name
                paths.write_whole(path, png)
                _, entry = attachments.add_file(
                    path, name=name, media_hint="image/png", delivery="inline", limits=limits,
                )
                return entry
        digest = hashlib.sha256(png).hexdigest()
        folder = self.profile(sid).parent.parent / "captures" / sid
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        path = folder / f"{digest}-{name}"
        if not path.exists():
            paths.write_whole(path, png, mode=0o600)
        return make_attachment_entry(
            f"att_{digest[:16]}", name=name, media_type="image/png", size_bytes=len(png),
            sha256=digest, path=path, delivery="inline",
            metadata={"width": frame.image_width, "height": frame.image_height},
        )
