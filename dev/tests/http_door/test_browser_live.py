"""Browser gates using the repository's locked Playwright dependency.

Profiles and all ZERO state are disposable. BROWSER_EXECUTABLE is an optional
browser override.
"""

import json
import os
import subprocess
import sys
import threading
import time
import tomllib
from urllib.parse import urlencode
from pathlib import Path

import pytest

from apps.http_door.door import Door
from apps.http_door.guard import sign_in_code
from browser_env import node_env
import paths as home_paths
from client.connection import Connection, NotRunning, read_token
from helpers import server_process
from model_key_fixture import (
    DEFAULT_MODEL,
    EMPTY_KEY,
    EVIDENCE,
    EXISTING_MODEL,
    FIRST_MODELS,
    NEW_KEY,
    REPLACEMENT_KEY,
    RETRIED_MODELS,
    RETRY_KEY,
    ROTATED_MODELS,
    SAVED_KEY,
    UPDATED_MODELS,
    context_picker_fixture,
    model_key_fixture,
    saved_model_key,
    screenshot_path,
    seed_model_picker_session,
)
# Expose the same live provider fixture to pytest in both apps.
from test_request_failures import KEY, live_model_failures

HERE = Path(__file__).parent


def test_scripted_browser_interactions():
    result = subprocess.run(
        ["node", str(HERE / "browser_feedback.mjs")],
        cwd="/tmp", env=node_env(), capture_output=True, text=True, timeout=90,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_live_browser_shows_model_request_failures(
    paths, tmp_path, live_model_failures,
):
    _, retry, fallback = live_model_failures
    door = Door(paths, 0, ensure=lambda: None)
    thread = threading.Thread(target=door.serve, daemon=True)
    thread.start()
    try:
        code = sign_in_code(read_token(paths.app_token))
        query = urlencode({"sign_in": code, "workspace": str(tmp_path)})
        entry = tmp_path / "failure-browser.json"
        entry.write_text(json.dumps({
            "url": f"http://zero.localhost:{door.port}/?{query}",
            "retry": str(retry), "fallback": str(fallback), "key": KEY,
        }))
        entry.chmod(0o600)
        result = subprocess.run(
            ["node", str(HERE / "browser_request_failures.mjs"), str(entry)],
            cwd=tmp_path, env=node_env(), capture_output=True, text=True, timeout=90,
        )
        assert result.returncode == 0, result.stdout + result.stderr
    finally:
        door.stop()
        thread.join(10)


def test_live_browser_pairing_and_turns(paths, tmp_path):
    with server_process(paths, tmp_path, [
            {"content": "Scripted browser answer"},
            {"content": "Scripted browser answer"},
            {"content": "Third answer to rewind"},
            {"tools": [("memory", {"target": "user", "action": "add",
                                   "text": "x" * 2_000 + "<TAIL>"})]}],
            shared_script=True, user_files=True):
        door = Door(paths, 0, ensure=lambda: None)
        thread = threading.Thread(target=door.serve, daemon=True)
        thread.start()
        try:
            code = sign_in_code(read_token(paths.app_token))
            entry = tmp_path / "browser-entry.json"
            workspace = tmp_path / "work"
            workspace.mkdir(exist_ok=True)
            query = urlencode({"sign_in": code, "workspace": str(workspace)})
            entry.write_text(json.dumps({
                "url": f"http://zero.localhost:{door.port}/?{query}",
                "workspace": str(tmp_path / "work"),
            }))
            entry.chmod(0o600)
            result = subprocess.run(
                ["node", str(HERE / "browser_live.mjs"), str(entry)],
                cwd="/tmp", env=node_env(), capture_output=True, text=True, timeout=90,
            )
            assert result.returncode == 0, result.stdout + result.stderr
        finally:
            door.stop()
            thread.join(10)


def test_browser_mode_and_network(paths, tmp_path):
    config = paths.home / "config.toml"
    mode = "workspace"
    config.write_text(f'mode = "{mode}"\nnetwork = "off"\nmodel = "scripted"\n'
                      'custom = "keep"\njudge_model = "retired"\n')
    with server_process(paths, tmp_path, [{"content": "Browser answer."}], use_config=True):
        door = Door(paths, 0, ensure=lambda: None)
        thread = threading.Thread(target=door.serve, daemon=True)
        thread.start()
        try:
            query = urlencode({
                "sign_in": sign_in_code(read_token(paths.app_token)),
                "workspace": str(tmp_path / "work"),
                "view": "new", "network": "off",
            })
            entry = tmp_path / "permissions-browser.json"
            entry.write_text(json.dumps({
                "url": f"http://zero.localhost:{door.port}/?{query}",
            }))
            entry.chmod(0o600)
            result = subprocess.run(
                ["node", str(HERE / "browser_permissions.mjs"), str(entry)],
                cwd=tmp_path, env=node_env(), capture_output=True, text=True, timeout=90,
            )
            assert result.returncode == 0, result.stdout + result.stderr
            saved = tomllib.loads(config.read_text())
            expected = ("full", "on")
            assert (saved["mode"], saved.get("network", "on")) == expected
            assert (saved["model"], saved["custom"]) == ("scripted", "keep")
            assert "judge_model" not in saved
        finally:
            door.stop()
            thread.join(10)


def test_browser_models_key_editor(paths, tmp_path, monkeypatch):
    baseline = os.environ.get("ZERO_MODEL_DIRECTORY_BASELINE") == "1"
    with model_key_fixture(monkeypatch) as providers:
        models = home_paths.models_file().read_bytes()
        config = home_paths.config_file().read_bytes()
        command = [sys.executable, str(HERE.parents[2] / "server" / "main.py")]
        with subprocess.Popen(command, cwd=tmp_path, stdout=subprocess.DEVNULL,
                              stderr=subprocess.PIPE, text=True) as server:
            try:
                connection = Connection(paths)
                deadline = time.monotonic() + 15
                while True:
                    try:
                        connection.hello()
                        break
                    except NotRunning:
                        assert server.poll() is None
                        assert time.monotonic() < deadline
                        time.sleep(0.05)
                session = seed_model_picker_session(connection, tmp_path / "work")
                discovery = [path for path, *_ in providers["deepseek"].seen if path.endswith("/models")]
                assert discovery == ["/v1/models"]
                providers["deepseek"].seen.clear()
                door = Door(paths, 0, ensure=lambda: None)
                thread = threading.Thread(target=door.serve, daemon=True)
                thread.start()
                try:
                    code = sign_in_code(read_token(paths.app_token))
                    entry = tmp_path / "model-keys-entry.json"
                    query = urlencode({"sign_in": code})
                    entry.write_text(json.dumps({
                        "url": f"http://zero.localhost:{door.port}/?{query}"
                        f"#session={session}",
                        "registryFile": str(home_paths.auth_file()),
                        "keyFile": str(home_paths.auth_local_file()), "key": NEW_KEY,
                        "replacement": REPLACEMENT_KEY, "retry": RETRY_KEY,
                        "empty": EMPTY_KEY, "baseline": baseline,
                        "first": FIRST_MODELS, "rotated": ROTATED_MODELS,
                        "updated": UPDATED_MODELS, "retried": RETRIED_MODELS,
                        "defaultModel": DEFAULT_MODEL, "existingModel": EXISTING_MODEL,
                        "evidence": str(screenshot_path("browser.png").parent)
                        if EVIDENCE else None,
                    }))
                    entry.chmod(0o600)
                    result = subprocess.run(
                        ["node", str(HERE / "browser_model_keys.mjs"), str(entry)],
                        cwd=tmp_path, env=node_env(), capture_output=True, text=True,
                        timeout=90,
                    )
                    assert result.returncode == 0, result.stdout + result.stderr
                    print(result.stdout, end="")
                    chosen = (DEFAULT_MODEL if baseline
                              else f"openai/{RETRIED_MODELS[0]}")
                    assert connection.runs_with(session)["model"] == chosen
                finally:
                    door.stop()
                    thread.join(10)
            finally:
                server.terminate()
                server.wait(timeout=15)
        assert home_paths.models_file().read_bytes() == models
        assert home_paths.config_file().read_bytes() == config
        assert bool(saved_model_key("deepseek") == SAVED_KEY)
        assert saved_model_key("openai") == (NEW_KEY if baseline else None)
        expected = ([] if baseline else [NEW_KEY, REPLACEMENT_KEY, REPLACEMENT_KEY,
                    RETRY_KEY, RETRY_KEY, EMPTY_KEY, REPLACEMENT_KEY])
        seen = providers["openai"].seen
        assert [request[0] for request in seen] == ["/v1/models"] * len(expected)
        assert [request[1] for request in seen] == [f"Bearer {key}" for key in expected]
        for name, provider in providers.items():
            if name == "openai":
                continue
            requests = [request[0] for request in provider.seen]
            expected = [] if name in ("private", "deepseek") else ["/v1/models"]
            assert requests == expected
        print("Only the changed provider was queried after priming. Zero inference.")


def test_browser_picker_resolves_exact_id_and_asks_unknown_once(
    paths, tmp_path, monkeypatch,
):
    launch = """
import sys
sys.path.insert(0, sys.argv[1])
from components.model import servers
from paths import Paths
from server.main import run

catalog = servers.catalog()
catalog["openai"] = {**catalog["openai"], "url": sys.argv[2]}
run(Paths())
"""
    with context_picker_fixture(monkeypatch) as (cloud, local):
        session = None
        for first in (True, False):
            command = [sys.executable, "-c", launch, str(HERE.parents[2]), cloud.url]
            server = subprocess.Popen(command, cwd=tmp_path, stdout=subprocess.DEVNULL)
            try:
                connection = Connection(paths)
                deadline = time.monotonic() + 15
                while True:
                    try:
                        connection.hello()
                        break
                    except NotRunning:
                        assert server.poll() is None and time.monotonic() < deadline
                        time.sleep(0.05)
                if first:
                    connection.set_model_server_key("openai", NEW_KEY)
                    session = seed_model_picker_session(connection, tmp_path / "work")
                door = Door(paths, 0, ensure=lambda: None)
                browser_door = threading.Thread(target=door.serve, daemon=True)
                browser_door.start()
                try:
                    code = sign_in_code(read_token(paths.app_token))
                    query = urlencode({"sign_in": code})
                    url = (
                        f"http://zero.localhost:{door.port}/?{query}#session={session}"
                    )
                    result = subprocess.run(
                        ["node", str(HERE / "browser_model_window.mjs"),
                         url, "first" if first else "reopened"],
                        cwd=tmp_path, env=node_env(), capture_output=True, text=True,
                        timeout=60,
                    )
                    assert result.returncode == 0, result.stdout + result.stderr
                    assert connection.runs_with(session)["model"] == "mine/unknown"
                    if not first:
                        connection.send("Answer after restart.", session=session)
                        with connection.watch(session) as events:
                            for event in events:
                                if event.get("settled"):
                                    break
                        records = connection.read(session)["records"]
                        last_turn = next(
                            row for row in reversed(records)
                            if row["entry"]["type"] == "sessions/turn_end"
                        )
                        assert last_turn["entry"]["fields"]["outcome"] == "answered"
                finally:
                    door.stop()
                    browser_door.join(10)
            finally:
                server.terminate()
                server.wait(timeout=15)
        assert cloud.seen and all(path == "/v1/models" for path, _, _ in cloud.seen)
        assert [body["model"] for path, _, body in local.seen
                if path == "/v1/responses"] == ["starter", "unknown"]


@pytest.mark.parametrize("cancel", [False, True])
def test_private_form_resumes_model_connection_setup(paths, tmp_path, cancel):
    from components.model import directory, servers
    from fake_server import FakeServer
    from test_credentials import TARGET, form, configure

    value = "synthetic-browser-api-key-7319"
    with FakeServer(key=value, models=["fixture"]) as provider:
        configure(provider.url)
        args = form()
        args["labels"] = servers.credential_labels(TARGET, provider.url)
        answer = "Cancelled." if cancel else "Model connection credential saved."
        script = [{"tools": [("credentials", args)]}, {"content": answer}]
        with server_process(paths, tmp_path, script):
            door = Door(paths, 0, ensure=lambda: None)
            thread = threading.Thread(target=door.serve, daemon=True)
            thread.start()
            try:
                code = sign_in_code(read_token(paths.app_token))
                entry = tmp_path / "private-entry.json"
                entry.write_text(json.dumps({
                    "url": f"http://zero.localhost:{door.port}/?sign_in={code}",
                    "workspace": str(tmp_path / "work"), "value": value,
                    "answer": answer, "cancel": cancel, "recipient": provider.url,
                }))
                entry.chmod(0o600)
                result = subprocess.run(
                    ["node", str(HERE / "browser_private.mjs"), str(entry)],
                    cwd="/tmp", env=node_env(), capture_output=True, text=True,
                    timeout=90,
                )
                assert result.returncode == 0, result.stdout + result.stderr
                if cancel:
                    assert saved_model_key(TARGET) is None
                else:
                    receiver = servers.find(TARGET)
                    key = servers.api_key(receiver)
                    assert directory.listing(receiver.url, key, server=TARGET, api=receiver.api)[0]["id"] == "fixture"
                    assert provider.seen[-1][1] == f"Bearer {value}"
                assert list(paths.sessions.glob("*.jsonl"))
                for log in paths.sessions.glob("*.jsonl"):
                    assert value not in log.read_text()
            finally:
                door.stop()
                thread.join(10)
