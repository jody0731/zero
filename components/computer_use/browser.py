"""Isolated Chrome sessions, DOM snapshots and explicit image captures."""

import base64
import json
import math
import os
import subprocess
import time
from contextlib import suppress

import paths
from components.computer_use.cdp import BrowserError, DevTools, PipeTransport
from components.computer_use.framing import Bounds, RawCapture, frame_capture
from components.computer_use.network import (
    NETWORK_OFF, BrowserNetwork, NetworkError,
)
from operating_system.computer_processes import VISIBLE_STOP_TIMEOUT_SECONDS, stop_process, wait_for
from components.sandbox.sandbox import harness_free_env
from operating_system.browser import Chrome, executable, has_display
from operating_system.display import POINTERS

PAGE_TIMEOUT_SECONDS = 10
RESTORE_TABS_TIMEOUT_SECONDS = 2
SESSION_FLUSH_SECONDS = 3.5
VISIBLE_TEXT_CHARS = 4000
DEFAULT_SNAPSHOT_LIMIT = 200

INTERACTIVE_ELEMENTS = (
    'a[href], button, input:not([type="hidden"]), select, textarea, summary, '
    '[contenteditable]:not([contenteditable="false"]), [tabindex]:not([tabindex="-1"]), '
    '[role="button"], [role="link"], [role="textbox"], [role="checkbox"], [role="radio"], '
    '[role="combobox"], [role="listbox"], [role="option"], [role="menuitem"], [role="tab"], '
    '[role="switch"], [role="slider"], [role="spinbutton"], [role="searchbox"]'
)
SNAPSHOT_SCRIPT = r"""
    ({selector, limit, id, interactive, textChars}) => {
        const root = selector ? document.querySelector(selector) : document.body || document.documentElement;
        if (!root) return {missing: true};
        const compact = (value, length) => String(value ?? "").replace(/\s+/g, " ").trim().slice(0, length);
        const candidates = [...root.querySelectorAll(interactive)];
        if (root.matches(interactive)) candidates.unshift(root);
        const isVisible = element => element.getClientRects().length &&
            (element.checkVisibility?.({visibilityProperty: true, opacityProperty: true}) ??
                getComputedStyle(element).visibility === "visible");
        const visible = candidates.filter(isVisible);
        const refs = visible.slice(0, limit);
        globalThis.zeroSnapshot = {id, refs, url: location.href};
        const inputRoles = {
            button: "button", submit: "button", reset: "button", checkbox: "checkbox",
            radio: "radio", range: "slider", number: "spinbutton", file: "button",
            search: "searchbox", image: "button"
        };
        const tagRoles = {
            a: "link", button: "button", select: "combobox", textarea: "textbox",
            summary: "button"
        };
        const elements = refs.map((element, index) => {
            const role = element.getAttribute("role") || tagRoles[element.localName] ||
                (element.localName === "input" ? inputRoles[element.type] || "textbox" :
                    element.isContentEditable ? "textbox" : element.localName);
            const labels = element.getAttribute("aria-labelledby")?.split(/\s+/).map(
                id => document.getElementById(id)?.innerText).filter(Boolean).join(" ");
            const name = labels || element.getAttribute("aria-label") ||
                (element.labels && [...element.labels].map(label => label.innerText).join(" ")) ||
                element.innerText || element.alt ||
                (role === "button" && element.type !== "file" ? element.value : "") ||
                element.getAttribute("placeholder") || element.title || element.name || "";
            const item = {ref: index + 1, role, name: compact(name, 160)};
            if (role !== "button" && !["password", "file"].includes(element.type) && "value" in element)
                item.value = compact(element.value, 160);
            if (element.disabled || element.getAttribute("aria-disabled") === "true")
                item.disabled = true;
            return item;
        });
        const text = root.innerText ?? (root.matches("text") ? [root] : [...root.querySelectorAll("text")])
            .filter(isVisible).map(node => node.textContent).join(" ");
        return {url: location.href, title: document.title, visible_text: compact(text, textChars),
                snapshot_id: id, elements, element_count: visible.length};
    }
"""
ELEMENT_SCRIPT = """
    ({ref, id, selector, operation}) => {
        const saved = globalThis.zeroSnapshot;
        if (ref !== null && (!saved || saved.id !== id || saved.url !== location.href))
            return {stale: true};
        const element = ref === null ? document.querySelector(selector) : saved.refs[ref - 1];
        if (!element?.isConnected) return {missing: true};
        if (operation === "focus") {
            element.focus();
            return {};
        }
        if (operation === "click") element.scrollIntoView({["block"]: "center", inline: "center"});
        const rect = element.getBoundingClientRect();
        if (!rect.width || !rect.height) return {missing: true};
        const x = rect.x + scrollX, y = rect.y + scrollY;
        return {x: Math.floor(x), y: Math.floor(y), width: Math.ceil(x + rect.width) - Math.floor(x),
                height: Math.ceil(y + rect.height) - Math.floor(y)};
    }
"""
MODIFIERS = {"alt": 1, "control": 2, "ctrl": 2, "meta": 4, "super": 4, "shift": 8}
NAMED_KEYS = {
    key.lower(): (key, code, number)
    for key, code, number in (
        ("Enter", "Enter", 13), ("Tab", "Tab", 9), ("Escape", "Escape", 27),
        ("Backspace", "Backspace", 8), ("Delete", "Delete", 46), ("Insert", "Insert", 45),
        ("Home", "Home", 36), ("End", "End", 35), ("PageUp", "PageUp", 33),
        ("PageDown", "PageDown", 34), ("ArrowLeft", "ArrowLeft", 37),
        ("ArrowUp", "ArrowUp", 38), ("ArrowRight", "ArrowRight", 39),
        ("ArrowDown", "ArrowDown", 40), (" ", "Space", 32),
    )
}
NAMED_KEYS.update({f"f{i}": (f"F{i}", f"F{i}", 111 + i) for i in range(1, 13)})
KEY_ALIASES = {
    "return": "enter", "esc": "escape", "space": " ",
    "left": "arrowleft", "right": "arrowright", "up": "arrowup", "down": "arrowdown",
}


def browser_key(shortcut):
    pieces = shortcut.split("+") if shortcut != "+" else ["+"]
    mask = 0
    for name in pieces[:-1]:
        bit = MODIFIERS.get(name.lower())
        if bit is None or mask & bit:
            raise BrowserError(f"Unknown browser shortcut {shortcut!r}.")
        mask |= bit
    key = pieces[-1]
    lowered = KEY_ALIASES.get(key.lower(), key.lower())
    if lowered in NAMED_KEYS:
        key, code, number = NAMED_KEYS[lowered]
    elif len(key) == 1 and key.isprintable():
        code = f"Key{key.upper()}" if key.isascii() and key.isalpha() else ""
        number = ord(key.upper()) if key.isascii() else 0
        if mask & MODIFIERS["shift"]:
            key = key.upper()
    else:
        raise BrowserError(f"Unknown browser key {key!r}.")
    return {"key": key, "code": code, "windowsVirtualKeyCode": number, "modifiers": mask}


class Browser:
    def __init__(self, profile, *, launcher=None, devtools_factory=None):
        self.profile = profile
        self.chrome = Chrome(subprocess.Popen if launcher is None else launcher)
        self.local_profile = launcher is None
        self.devtools_factory = DevTools if devtools_factory is None else devtools_factory
        self.policy = BrowserNetwork("on")
        self.settings = None
        self.process = None
        self.visible_process = None
        self.visible_session_snapshot = None
        self.cdp = None
        self.tabs = []
        self.page = None
        self.attached = {}
        self.worlds = {}
        self.snapshot_id = 0
        self.last_url = "about:blank"
        self.capture = None

    def configure(self, network, viewport):
        config = (network, viewport)
        if self.settings != config:
            self.close()
            self.policy = BrowserNetwork(network)
            self.settings = config

    def _command(self, arguments, *, visible=False):
        binary = executable()
        if binary is None:
            raise BrowserError("Chrome or Chromium is unavailable.")
        self.profile.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.profile.mkdir(mode=0o700, exist_ok=True)
        self.profile.chmod(0o700)
        env = harness_free_env()
        if not visible:
            for name in POINTERS:
                env.pop(name, None)
        flags = [
            f"--user-data-dir={self.profile}", "--no-first-run", "--no-default-browser-check",
            "--disable-background-networking", "--disable-sync",
        ]
        return [binary, *flags, *arguments], env

    def _open_pipe(self, arguments):
        self.process, read_fd, write_fd = self.chrome.headless(*self._command(arguments))
        try:
            transport = PipeTransport(read_fd, write_fd)
        except BaseException:
            os.close(read_fd)
            os.close(write_fd)
            raise
        try:
            return self.devtools_factory(transport)
        except BaseException:
            transport.close()
            raise

    def start(self, *, restore=True):
        if self.policy.network == "off":
            raise BrowserError(NETWORK_OFF)
        if self.visible_process is not None:
            raise BrowserError("Chrome is waiting for private sign-in.")
        if self.cdp is not None and not self.cdp.closed and self.process.poll() is None:
            return
        self.close()
        width, height = self.settings[1]
        try:
            # Remove an address file left by a prior dev build.
            (self.profile / "DevToolsActivePort").unlink(missing_ok=True)
            restore_tabs = restore and any((self.profile / "Default" / "Sessions").glob("Session_*"))
            arguments = ["--headless=new", "--disable-gpu", "--remote-debugging-pipe",
                         f"--window-size={width},{height}"]
            if not restore_tabs:
                arguments.append("about:blank")
            self.cdp = self._open_pipe(arguments)
            if self.select_startup_tab(restore_tabs):
                # Chrome can advertise the restored URL before the first
                # document replaces about:blank in the selected renderer.
                self.wait_for_page(restoring=True)
                return
            if restore and self.last_url != "about:blank":
                try:
                    self.policy.check_url(self.last_url)
                except NetworkError:
                    self.last_url = "about:blank"
                else:
                    self.navigate(self.last_url)
        except BaseException:
            self.close()
            raise

    def select_startup_tab(self, restore_tabs):
        def ready():
            tabs = self.refresh_tabs()
            urls = [info["url"] for info in tabs.values()]
            if not urls or not all(urls):
                return None
            if restore_tabs and not any(url.startswith(("http://", "https://")) for url in urls):
                return None
            return tabs

        try:
            if restore_tabs:
                tabs = wait_for(self.process, ready, "Chrome's restored tabs",
                                timeout_seconds=RESTORE_TABS_TIMEOUT_SECONDS)
            else:
                tabs = wait_for(self.process, ready, "Chrome's startup tabs")
        except TimeoutError:
            tabs = self.refresh_tabs()
        allowed = []
        for target, info in tabs.items():
            url = info["url"]
            if url != "about:blank":
                try:
                    self.policy.check_url(url)
                except NetworkError:
                    continue
                allowed.append(target)
        if restore_tabs and allowed:
            target = self.restored_tab(allowed)
        else:
            target = next((tab for tab, info in tabs.items() if info["url"] == "about:blank"), None)
            target = target if target is not None else self.create_tab()
        self.select_tab(target)
        for tab in tabs:
            if tab != target and (not restore_tabs or tab not in allowed):
                if not self.cdp.command("Target.closeTarget", {"targetId": tab}).get("success"):
                    raise BrowserError("Chrome could not close an unwanted startup tab.")
        self.refresh_tabs()
        return restore_tabs and bool(allowed)

    def restored_tab(self, allowed):
        newest = allowed[-1]
        if len(allowed) == 1:
            return newest
        visible = None
        for target in reversed(allowed):
            with suppress(BrowserError):
                self.select_tab(target)
                state = self.evaluate(
                    '[document.visibilityState === "visible", document.hasFocus()]', isolated=True,
                )
                if state is not None:
                    is_visible, has_focus = state
                    if has_focus:
                        return target
                    if is_visible and visible is None:
                        visible = target
        return visible if visible is not None else newest

    def close(self):
        cdp, self.cdp = self.cdp, None
        try:
            if cdp is not None:
                with suppress(BrowserError):
                    cdp.command("Browser.close", timeout_seconds=1)
                cdp.close()
                if self.process is not None:
                    with suppress(subprocess.TimeoutExpired):
                        self.process.wait(timeout=1)
        finally:
            stop_process(self.process)
            self.process = None
            self.attached.clear()
            self.worlds.clear()
            self.tabs.clear()
            self.page = None
            self.capture = None

    def sign_in_url(self, url):
        if url is None and self.cdp is not None and not self.cdp.closed:
            url = self.document().get("url")
        url = url or self.last_url
        if url != "about:blank":
            self.policy.check_url(url)
        return url

    def session_snapshot(self):
        files = set()
        for path in (self.profile / "Default" / "Sessions").glob("Session_*"):
            with suppress(OSError):
                info = path.stat()
                files.add((path.name, info.st_mtime_ns, info.st_size))
        return files

    def open_visible(self, url, *, record_pid):
        self.last_url = url
        if not has_display():
            return f"No desktop display is available. The browser profile is {self.profile} (page {url})."
        preferences_path = self.profile / "Default" / "Preferences"
        try:
            preferences = json.loads(preferences_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            preferences = {}
        preferences.setdefault("session", {})["restore_on_startup"] = 1
        paths.write_whole(preferences_path, json.dumps(preferences), mode=0o600)
        opening = True
        try:
            with self.chrome.visible(*self._command([url], visible=True)) as process:
                opening = False
                self.visible_process = process
                if self.local_profile:
                    self.visible_session_snapshot = self.session_snapshot()
                record_pid(process.pid)
        except OSError:
            if not opening:
                raise
            return f"The sign-in window could not open. The browser profile is {self.profile} (page {url})."
        return f"The private browser window uses {self.profile} (page {url})."

    def close_visible(self, *, preserve_session=False):
        process = self.visible_process
        if process is None:
            return
        if preserve_session and self.visible_session_snapshot is not None:
            # Chrome debounces navigation saves. Give it time to write the session before SIGTERM.
            deadline = time.monotonic() + SESSION_FLUSH_SECONDS
            while process.poll() is None:
                updated = self.session_snapshot() - self.visible_session_snapshot
                if any(size > 100 for _, _, size in updated):
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                time.sleep(min(0.05, remaining))
        stop_process(process, timeout_seconds=VISIBLE_STOP_TIMEOUT_SECONDS)
        self.visible_process = None
        self.visible_session_snapshot = None

    def command(self, method, params=None):
        return self.cdp.command(method, params, session_id=self.attached[self.page])

    def refresh_tabs(self):
        known = {
            item["targetId"]: item for item in self.cdp.command("Target.getTargets")["targetInfos"]
            if item["type"] == "page"
        }
        self.tabs[:] = [tab for tab in self.tabs if tab in known]
        self.tabs.extend(tab for tab in known if tab not in self.tabs)
        for target in self.attached.keys() - known.keys():
            self.attached.pop(target)
            self.worlds.pop(target, None)
        return known

    def create_tab(self):
        return self.cdp.command("Target.createTarget", {"url": "about:blank"})["targetId"]

    def select_tab(self, target):
        self.page = target
        if target in self.attached:
            return
        session_id = self.cdp.command(
            "Target.attachToTarget", {"targetId": target, "flatten": True},
        )["sessionId"]
        self.attached[target] = session_id
        try:
            self.command("Page.enable")
            width, height = self.settings[1]
            self.command("Emulation.setDeviceMetricsOverride", {
                "width": width, "height": height, "deviceScaleFactor": 1, "mobile": False,
            })
        except BrowserError:
            self.attached.pop(target, None)
            with suppress(BrowserError):
                self.cdp.command("Target.detachFromTarget", {"sessionId": session_id})
            raise

    def navigate(self, url):
        self.policy.check_url(url)
        result = self.command("Page.navigate", {"url": url})
        if result.get("errorText"):
            raise BrowserError(f"Chrome could not open the page. {result['errorText']}")
        self.wait_for_page(result.get("loaderId"))

    def document(self):
        return self.command("Page.getFrameTree")["frameTree"]["frame"]

    def evaluate(self, script, data=None, *, isolated=False):
        params = {"expression": script, "returnByValue": True}
        if data is not None:
            params["expression"] = f"({script})({json.dumps(data)})"
        if isolated:
            document = self.document()
            frame = (document["id"], document["loaderId"])
            known, context = self.worlds.get(self.page, (None, None))
            if frame != known:
                context = self.command("Page.createIsolatedWorld", {
                    "frameId": document["id"], "worldName": "ZERO browser",
                })["executionContextId"]
                self.worlds[self.page] = (frame, context)
            params["contextId"] = context
        answer = self.command("Runtime.evaluate", params)
        if "exceptionDetails" in answer:
            raise BrowserError("Chrome could not inspect the requested page or selector.")
        return answer["result"].get("value")

    def wait_for_page(self, loader_id=None, *, restoring=False):
        deadline = time.monotonic() + PAGE_TIMEOUT_SECONDS
        ready = 'document.documentElement && document.readyState !== "loading"'
        while True:
            with suppress(BrowserError):
                document = self.document()
                matches = loader_id is None or document.get("loaderId") == loader_id
                pending = restoring and document.get("url") in (None, "", "about:blank")
                if matches and not pending and self.evaluate(ready):
                    return
            if time.monotonic() >= deadline:
                raise BrowserError("Chrome did not finish loading the page in time.")
            time.sleep(0.025)

    def snapshot(self, *, selector=None, limit=DEFAULT_SNAPSHOT_LIMIT):
        self.wait_for_page()
        self.snapshot_id += 1
        result = self.evaluate(SNAPSHOT_SCRIPT, {
            "selector": selector, "limit": limit, "id": self.snapshot_id,
            "interactive": INTERACTIVE_ELEMENTS, "textChars": VISIBLE_TEXT_CHARS,
        }, isolated=True)
        if result.get("missing"):
            raise BrowserError("The selector did not match a page element.")
        self.last_url = result["url"]
        return result

    def element(self, args, operation):
        ref = args.get("ref")
        if ref is not None and args.get("snapshot_id", self.snapshot_id) != self.snapshot_id:
            raise BrowserError("That snapshot_id is stale. Take a new snapshot before using its refs.")
        result = self.evaluate(ELEMENT_SCRIPT, {
            "ref": ref, "id": self.snapshot_id, "selector": args.get("selector"),
            "operation": operation,
        }, isolated=True)
        if result.get("stale"):
            raise BrowserError("That snapshot_id is stale. Take a new snapshot before using its refs.")
        if result.get("missing"):
            raise BrowserError("The requested element is no longer available.")
        return None if operation == "focus" else Bounds(**result)

    def viewport(self):
        metrics = self.command("Page.getLayoutMetrics")
        view = metrics["cssVisualViewport"]
        content = metrics["cssContentSize"]
        return (
            Bounds(math.floor(view["pageX"]), math.floor(view["pageY"]),
                   math.floor(view["clientWidth"]), math.floor(view["clientHeight"])),
            Bounds(math.floor(content["x"]), math.floor(content["y"]),
                   math.ceil(content["width"]), math.ceil(content["height"])),
        )

    def preview(self):
        """Sample the selected viewport without changing the last agent capture."""
        if not self.cdp or self.page not in self.attached or self.visible_process is not None:
            raise BrowserError("The isolated page is unavailable.")
        response = self.cdp.command(
            "Page.captureScreenshot", {"format": "png", "captureBeyondViewport": False},
            session_id=self.attached[self.page], timeout_seconds=1,
        )
        return base64.b64decode(response["data"], validate=True)

    def screenshot(self, args):
        scope, detail = args.get("scope", "viewport"), args.get("detail", "standard")
        self.wait_for_page()
        document = self.document()
        viewport, content = self.viewport()
        if scope == "viewport":
            box = viewport
        elif scope == "region":
            x, y, width, height = args["region"]
            box = viewport.intersection(Bounds(viewport.x + x, viewport.y + y, width, height))
        elif scope == "element":
            box = content.intersection(self.element(args, "capture"))
        else:
            box = content
        image = self.command("Page.captureScreenshot", {
            "format": "png", "captureBeyondViewport": scope != "viewport",
            "clip": {"x": box.x, "y": box.y, "width": box.width, "height": box.height, "scale": 1},
        })
        raw = RawCapture(base64.b64decode(image["data"], validate=True), box)
        native, delivered, frame = frame_capture(raw, scope, detail)
        self.capture = (self.page, document["loaderId"], document["url"], frame)
        return (self.page, box.x, box.y, box.width, box.height), native, delivered, frame

    def click(self, args):
        if "ref" in args:
            box = self.element(args, "click")
            x, y = box.x + box.width // 2, box.y + box.height // 2
        elif self.capture is not None:
            page, loader, url, frame = self.capture
            document = self.document()
            if (page, loader, url) != (self.page, document["loaderId"], document["url"]):
                raise BrowserError("The page changed after the last screenshot. Take a new screenshot.")
            x, y = frame.to_display(*args["coordinate"])
        else:
            x, y = args["coordinate"]
            view, _ = self.viewport()
            if not (0 <= x < view.width and 0 <= y < view.height):
                raise BrowserError("The click target is outside the browser viewport.")
            self.mouse("mousePressed", x, y)
            self.mouse("mouseReleased", x, y)
            return
        view, _ = self.viewport()
        if not (view.x <= x < view.x + view.width and view.y <= y < view.y + view.height):
            self.evaluate("([x,y]) => scrollTo({left:x,top:y,behavior:'instant'})",
                          [x - view.width // 2, y - view.height // 2])
            view, _ = self.viewport()
        if not (0 <= x - view.x < view.width and 0 <= y - view.y < view.height):
            raise BrowserError("The click target is outside the browser viewport.")
        self.mouse("mousePressed", x - view.x, y - view.y)
        self.mouse("mouseReleased", x - view.x, y - view.y)

    def mouse(self, event, x, y):
        self.command("Input.dispatchMouseEvent", {
            "type": event, "x": x, "y": y, "button": "left",
            "buttons": 1 if event == "mousePressed" else 0, "clickCount": 1,
        })

    def type_text(self, args):
        if "ref" in args:
            self.element(args, "focus")
        self.command("Input.insertText", {"text": args["text"]})
        if args.get("submit"):
            self.press("Enter")

    def press(self, key):
        event = browser_key(key)
        text = event["key"]
        if not event["modifiers"] & 7 and (len(text) == 1 or text == "Enter"):
            event["text"] = "\r" if text == "Enter" else text
        self.command("Input.dispatchKeyEvent", {"type": "keyDown", **event})
        event.pop("text", None)
        self.command("Input.dispatchKeyEvent", {"type": "keyUp", **event})

    def scroll(self, direction, amount):
        self.evaluate("dy => scrollBy({top:dy,behavior:'instant'})",
                      -amount if direction == "up" else amount)

    def back(self):
        history = self.command("Page.getNavigationHistory")
        index = history["currentIndex"]
        if not index:
            return
        item = history["entries"][index - 1]
        if item["url"] != "about:blank":
            self.policy.check_url(item["url"])
        self.command("Page.navigateToHistoryEntry", {"entryId": item["id"]})
        deadline = time.monotonic() + PAGE_TIMEOUT_SECONDS
        while True:
            current = self.command("Page.getNavigationHistory")
            if current["currentIndex"] != index:
                return
            if time.monotonic() >= deadline:
                raise BrowserError("Chrome did not finish going back in time.")
            time.sleep(0.025)

    def tab_action(self, action, index):
        known = self.refresh_tabs()
        if action in ("close", "switch"):
            if index is None or not 1 <= index <= len(self.tabs):
                raise BrowserError("That browser tab number is unavailable.")
            target = self.tabs[index - 1]
            if action == "switch":
                self.select_tab(target)
            else:
                if len(self.tabs) == 1:
                    self.select_tab(self.create_tab())
                if not self.cdp.command("Target.closeTarget", {"targetId": target}).get("success"):
                    raise BrowserError("Chrome could not close that browser tab.")
                if self.page == target:
                    remaining = [tab for tab in self.tabs if tab != target]
                    self.select_tab(remaining[min(index - 1, len(remaining) - 1)])
        elif action == "new":
            self.select_tab(self.create_tab())
        if action != "list":
            known = self.refresh_tabs()
        if action == "close":
            self.tabs[:] = [tab for tab in self.tabs if tab != target]
        return [
            {"index": number, "url": known[tab]["url"], "title": known[tab]["title"],
             "active": tab == self.page}
            for number, tab in enumerate(self.tabs, start=1)
        ]
