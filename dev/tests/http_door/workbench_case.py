"""One workbench workflow against the real server, store, Git and HTTP door."""

from concurrent.futures import ThreadPoolExecutor, wait
import json
import os
import shlex
import sys
from pathlib import Path
import subprocess
import threading
import time
from unittest.mock import patch

from apps.http_door import desktop, launcher
from apps.http_door.door import Door, PING_SECONDS
from browser_env import node_env
from client.connection import Connection
from helpers import init_git_worktree, server_process
from fake_server import FakeServer
from model_key_fixture import picker_directory
from protocol.messages import request


HERE = Path(__file__).resolve().parent
LINES = ["Opening note", *[f"Line {number}" for number in range(20)], "Closing note"]
MEMORY = "Keep release notes factual.\n" + ("x" * 2050) + "<TAIL>"
ROLE = "Check the evidence behind each claim."


def conversation(url):
    return [
        {"tools": [("memory", {
            "action": "add", "target": "user", "text": MEMORY, "reason": "Record the review plan",
        })]},
        {"tools": [("memory", {
            "action": "add", "target": "project", "text": MEMORY, "reason": "Share the review plan",
        })]},
        {"content": "Plan recorded."},
        {"reasoning": "The review is complete. I’ll save the final text in the checkout.",
         "tools": [("write_file", {"path": "report.txt", "content": "Delivered copy\n"})]},
        {"reasoning": "**The file is ready.** I’ll attach `report.txt` to the conversation.",
         "drip": 0.4, "tools": [("present_file", {"path": "report.txt", "title": "Report"})]},
        {"content": "File delivered."},
        {"tools": [("browser", {"action": "open", "url": url})]},
        {"content": "Preview open."},
        {"tools": [("browser", {
            "action": "pause_for_sign_in", "instructions": "View the private test window.", "url": url,
        })]},
        {"content": "Control returned."},
        {"tools": [("run_command", {
            "command": (
                "printf 'phase one\\n'; "
                "until test -f .release-output; do sleep 0.1; done; "
                "printf 'phase two\\n' >&2; sleep 90"
            ),
            "background": True,
        })]},
        {"content": "Job running."},
        {"tools": [("start_subagent", {
            "task": "Read this supplied evidence.", "title": "Reader", "frame": ROLE, "tools": [],
        })]},
        # The stopped job and each completed agent turn can also wake the
        # parent, depending on when it takes the next queued message.
        *[{"content": "Review complete."} for _ in range(10)],
    ]


def git(folder, *args):
    return subprocess.check_output(["git", "-C", str(folder), *args])


def run_client(tmp_path, entry, env, display, retire):
    def drive():
        return subprocess.run(
            ["node", str(HERE / "browser_workbench.mjs"), str(entry)], env=env,
            cwd=tmp_path, capture_output=True, timeout=120, text=True,
        )

    if display is None:
        return drive()
    with ThreadPoolExecutor(max_workers=1) as runner:
        result = runner.submit(drive)
        for flag, chord in [("open-folder", "ctrl+o"), ("summon", "ctrl+shift+space"),
                            ("context", "ctrl+shift+alt+space")]:
            while not (tmp_path / flag).exists():
                if wait([result], timeout=0.05).done:
                    return result.result()
            display.press_key(chord)
        while not (tmp_path / "retire-door").exists():
            if wait([result], timeout=0.05).done:
                return result.result()
        retire()
        (tmp_path / "retired").touch()
        return result.result()


def exercise(paths, tmp_path, *, installed=None, display=None):
    work = tmp_path / "work"
    init_git_worktree(work)
    original = ("\r\n".join(LINES) + "\r\n").encode().replace(b"Line 8\r\n", b"Line 8\n")
    (work / "release notes.txt").write_bytes(original)
    git(work, "add", "release notes.txt")
    git(work, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-m", "First")
    # A drawer command must reach the real CLI, even with an isolated PATH.
    command = tmp_path / "zero"
    argv = [sys.executable, "-I", str(HERE.parents[2] / "apps" / "cli" / "main.py")]
    command.write_text('#!/bin/sh\nexec ' + shlex.join(argv) + ' "$@"\n', encoding="utf-8")
    command.chmod(0o700)
    with (patch.dict(os.environ, PATH=str(tmp_path) + os.pathsep + os.environ["PATH"], SHELL="/bin/bash"),
          Door(paths, 0, ensure=lambda: None) as door, picker_directory() as cloud,
          FakeServer(models=["local/reviewer", "scripted"]) as local):
        (paths.home / "models.toml").write_text(
            f'[ollama]\ncontext_window=128000\nurl="{local.url}"\n[openai]\nurl="{cloud.url}"\n',
            encoding="utf-8",
        )
        (paths.home / "config.toml").write_text(
            f'search_service = "off"\n[http_door]\nport = {door.port}\n', encoding="utf-8")
        if installed:
            # Start the first listener as a process, so we can kill it
            # together with every persistent browser connection.
            door.server_close()
            initial = subprocess.Popen(launcher.door_command(), stdout=subprocess.DEVNULL,
                                       stderr=subprocess.DEVNULL)

            def retire():
                if initial.poll() is None:
                    initial.kill()
                initial.wait(5)
        else:
            http = threading.Thread(target=door.serve, daemon=True)
            http.start()

            def retire():
                door.stop()
                http.join(5)
        try:
            # A local, static page with no client pairing or login data.
            url = f"http://127.0.0.1:{door.port}/ui/favicon-light-still.svg"
            with server_process(
                paths, tmp_path, conversation(url), use_config=True, shared_script=True, user_files=True,
                virtual_display=bool(installed), simulate_chrome=not installed,
            ):
                connection = Connection(paths)
                sid = connection.start(
                    "Check the launch", workspace=str(work), mode="workspace", network="on",
                    worktree=True, subagents=True,
                )["session"]
                directory = Path(connection.call(request("workspace/checkout", session=sid))["directory"])
                assert directory != work and directory.is_relative_to(paths.worktrees)
                board = connection.call(request(
                    "board/command", action="open", name="Release", members=[sid], id="release",
                ))["board"]["board_id"]
                connection.call(request(
                    "board/command", action="post", board_id=board, text="Review @all", id="first",
                ))
                config = {
                    "session": sid, "directory": str(directory), "role": ROLE, "board": board,
                    "work": str(work), "memory": MEMORY, "path": str(directory / "release notes.txt"),
                }
                launch = {"session": sid, "workspace": str(directory)}
                env = node_env()
                if installed:
                    config["electron"] = installed["electron"]
                    config["devCommand"] = str(command)
                    config["main"] = str(desktop.DESKTOP / "main.js")
                    start = desktop.configuration(paths, launch, installed)
                    start["bridge"][-1] = str(HERE / "idle_bridge.py")
                    env["ZERO_DESKTOP_START"] = json.dumps(start)
                else:
                    config["url"] = launcher.open_page(paths, launch, report=print)
                entry = tmp_path / "workbench.json"
                entry.write_text(json.dumps(config))
                result = run_client(tmp_path, entry, env, display, retire)
                assert result.returncode == 0, result.stdout + result.stderr
                assert "Workbench verified" in result.stdout
                for row in connection.sessions():
                    assert row["state"] != "failed", (row["title"], connection.history(row["id"])[0][-1])
                assert (paths.home / "ZERO.md").read_text().count(MEMORY) == 1
                assert (directory / "ZERO.md").read_text().count(MEMORY) == 1
                assert (work / "release notes.txt").read_bytes() == original
                assert not (work / "ZERO.md").exists()
                assert not (work / "report.txt").exists()
                assert (directory / "report.txt").read_text() == "Delivered copy\n"
                saved = original.replace(b"Opening note", b"First edit").replace(b"Closing note", b"Last edit")
                assert (directory / "release notes.txt").read_bytes() == saved
                assert git(directory, "diff", "--cached") == b""
                feed = connection.call(request("board/feed", session=sid, board_id=board))
                assert {item["name"] for item in feed["boards"]} == {"Release", "Notes"}
                assert [(post["seq"], post["text"]) for post in feed["posts"]] == [
                    (1, "Review @all"), (2, "Second post @" + sid), (3, "From another client"),
                ]
                assert feed["posts"][1]["mentions"] == [sid]
                assert connection.call(request("computer/status", session=sid))["paused"] == []
        finally:
            retire()
            if installed:
                # Two silent ping writes can be needed to see a disconnected browser.
                until = time.monotonic() + 2 * PING_SECONDS + 10
                while time.monotonic() < until:
                    if not launcher.knock(door.port, 0.1):
                        break
                    time.sleep(0.1)
                assert not launcher.knock(door.port, 0.1)
