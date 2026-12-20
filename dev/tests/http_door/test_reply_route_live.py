"""Exercise the shipped app and SDK against a strict loopback provider."""

from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from urllib.parse import urlencode
from uuid import uuid4

import pytest

from apps.http_door.guard import sign_in_code
from browser_env import node_env
from client.connection import Connection, NotRunning, ProtocolError, read_token
from credential_fixtures import seed_model_key
from fake_server import FakeServer
from first_party import chat_metadata
from components.model import servers


HERE = Path(__file__).parent
SOL = "prism"
KEY = "synthetic-reply-route"
OPAQUE = "synthetic-provider-reasoning"
REASONING = {
    "id": "rs_test", "type": "reasoning", "encrypted_content": OPAQUE, "summary": [],
}
CALL = {
    "id": "fc_test", "type": "function_call", "call_id": "call_proof",
    "name": "read_file", "arguments": '{"path":"proof.txt"}', "status": "completed",
}
REPLAYED_REASONING = {
    key: value for key, value in REASONING.items() if key != "id"
}
REPLAYED_CALL = {
    key: value for key, value in CALL.items() if key != "id"
}
REJECTION = (
    "Function tools with reasoning_effort are not supported for prism "
    "in /v1/chat/completions. To use function tools, use /v1/responses or "
    "set reasoning_effort to 'none'."
)
# Redirect at the HTTP transport boundary before startup. The shipped catalog,
# selected URL, SDK serialization, server, and browser code still run normally.
LAUNCH_SERVER = """
import httpx2 as httpx
import sys

target = httpx.URL(sys.argv[2])
send = httpx.HTTPTransport.handle_request
direct = httpx.HTTPTransport()

def redirect(self, request):
    host = request.url.host
    if host == "api.openai.com":
        request.url = target.copy_with(raw_path=request.url.raw_path)
        request.headers["host"] = target.netloc.decode()
        return send(direct, request)
    elif host not in {"127.0.0.1", "localhost"}:
        raise httpx.ConnectError("This fixture has no upstream transport.")
    return send(self, request)

httpx.HTTPTransport.handle_request = redirect
sys.path.insert(0, sys.argv[1])
from server.main import main
raise SystemExit(main([]))
"""
TERMINAL = """
import asyncio
import sys
import threading
import time

sys.path.insert(0, sys.argv[1])
from apps.tui.app import ZeroApp
from apps.tui.dialogs import ChoiceView
from apps.tui.settings_view import SettingsView
from client.connection import Connection
from paths import Paths
from textual.widgets import OptionList

async def until(pilot, check):
    deadline = time.monotonic() + 8
    while not check():
        assert time.monotonic() < deadline
        await pilot.pause(0.05)

async def check():
    client = Connection(Paths())
    history, capabilities = client.history, client.features
    reading, release_history = threading.Event(), threading.Event()
    checking, release_features = threading.Event(), threading.Event()
    delay = threading.Event()

    def read(*args, **kwargs):
        reading.set()
        assert release_history.wait(8)
        return history(*args, **kwargs)

    def features(*args, **kwargs):
        if delay.is_set():
            checking.set()
            assert release_features.wait(8)
        return capabilities(*args, **kwargs)

    client.history, client.features = read, features
    app = ZeroApp(client, sys.argv[3], session=sys.argv[2], defaults=client.hello())
    async with app.run_test(size=(125, 42)) as pilot:
        await until(pilot, reading.is_set)
        draft = "Do not submit with stale Off."
        field = app.view.query_one("#message")
        field.value = draft
        await pilot.press("enter")
        assert field.value == draft
        release_history.set()
        await until(pilot, lambda: app.client.session == sys.argv[2])
        assert field.value == draft
        field.value = ""
        await pilot.press(*"/model", "enter")
        await until(pilot, lambda: isinstance(app.screen, SettingsView))
        view = app.screen
        await until(pilot, lambda: "off (unavailable)" in
                    str(view.query_one("#rows").render()))
        await pilot.press("down", "enter")
        await until(pilot, lambda: isinstance(app.screen, ChoiceView))
        choices = app.screen.query_one(OptionList)
        off = choices.get_option_at_index(app.screen.values.index("off"))
        assert off.disabled
        assert "off (unavailable)" in str(off.prompt)
        await pilot.press("escape", "escape")
        await until(pilot, lambda: app.screen is app.view)
        field.value = draft
        delay.set()
        await pilot.press("enter")
        await until(pilot, checking.is_set)
        assert app.client.composer_sends is not None
        assert field.value == ""
        release_features.set()
        await until(pilot, lambda: app.client.composer_sends is None)
        assert field.value == draft
        assert not any(
            (r.get("entry", {}).get("fields") or {}).get("text") == draft
            for r in client.read(sys.argv[2])["records"]
        )
    print("Terminal reopened the saved Off, displayed it as unavailable, "
          "and kept the message in the composer.")

asyncio.run(check())
"""


def openai_reply(handler, body):
    def fail(message):
        handler.answer(400, {"error": {"message": message}})
        return True

    if handler.path == "/v1/chat/completions":
        if body.get("tools") and body.get("reasoning_effort") == "high":
            return fail(REJECTION)
        return fail("This integration requires the declared tools and High.")
    if (handler.path != "/v1/responses" or body.get("model") != SOL
            or body.get("reasoning") != {"effort": "high", "summary": "auto"}
            or body.get("include") != ["reasoning.encrypted_content"]
            or body.get("store") is not False
            or not any(t["type"] == "function" and t["name"] == "read_file"
                       for t in body.get("tools", []))):
        return fail("Expected stateless Responses with High and ZERO's tools.")
    items = body["input"]
    users = [i["content"].partition("\n\n[Sent ")[0]
             for i in items if i.get("role") == "user"]
    output = next((i for i in items if i["type"] == "function_call_output"), None)
    last = users[-1]
    if output:
        index = items.index(output)
        baseline = os.environ.get("ZERO_REPLY_BASELINE") == "1"
        preceding = items[index - 2:index]
        # Stateless store=false replay strips server-minted top-level "id" fields
        # while preserving encrypted_content, summary, call_id, name, and arguments.
        expected = [REASONING, CALL] if baseline else [REPLAYED_REASONING, REPLAYED_CALL]
        if (preceding != expected
                or (not baseline and any("id" in item for item in preceding))
                or output["call_id"] != CALL["call_id"]):
            return fail("The returned reasoning and function call must precede "
                        "their result, with stripped server IDs and intact "
                        "encrypted content, call_id, and arguments.")
        marker = re.search(r"marker-[a-f0-9]{32}", output["output"])
        if not marker:
            return fail("The read tool did not return the marker.")
        confirmed = any("Confirm the previous marker." in user for user in users)
        prefix = ("Still " if confirmed
                  else "Read the marker ")
        reply = prefix + marker[0]
        result = []
    elif last == "Read proof.txt and tell me its marker.":
        reply, result = None, [REASONING, CALL]
    elif last == "oi":
        reply, result = "Oi!", []
    else:
        return fail("Expected the greeting or the tool workflow.")
    handler.send_response(200)
    handler.send_header("Content-Type", "text/event-stream")
    handler.end_headers()
    number = iter(range(10))
    if reply is not None:
        handler.typed("response.output_text.delta", number, output_index=0,
                      content_index=0, item_id="msg_test",
                      delta=reply, logprobs=[])
    for index, item in enumerate(result):
        # Some streams carry complete reasoning only in the terminal response.
        if item["type"] == "function_call":
            handler.typed("response.output_item.done", number, output_index=index,
                          item=item)
    handler.typed("response.completed", number, response={
        "id": "resp_test", "object": "response", "created_at": 0, "model": SOL,
        "status": "completed", "output": result, "tool_choice": "auto",
        "parallel_tool_calls": True, "tools": [],
    })
    return True


@contextmanager
def browser_entry(paths, scratch, app, provider):
    python = os.environ.get("ZERO_REPLY_PYTHON", sys.executable)
    server = subprocess.Popen(
        [python, "-I", "-c", LAUNCH_SERVER, str(app), provider],
        cwd=scratch,
    )
    door = None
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
        door = subprocess.Popen(
            [python, "-I", str(app / "apps/http_door/main.py"), "serve"],
            cwd=scratch,
        )
        code = sign_in_code(read_token(paths.app_token))
        query = urlencode({"sign_in": code, "workspace": str(scratch)})
        yield connection, f"http://zero.localhost:{paths.http_door_port}/?{query}"
    finally:
        for process in (door, server):
            if process is not None:
                process.terminate()
                process.wait(timeout=15)


def browser(scratch, **entry):
    path = scratch / "reply-entry.json"
    path.touch(mode=0o600)
    path.write_text(json.dumps(entry))
    ran = subprocess.run(
        ["node", str(HERE / "browser_model_reply.mjs"), str(path)],
        cwd=scratch, env=node_env(), text=True, capture_output=True, timeout=80,
    )
    assert ran.returncode == 0, ran.stdout + ran.stderr
    return ran.stdout.strip()


def test_browser_effort_pickers_read_live_models_without_inference(paths, tmp_path):
    app = HERE.parents[2]
    values = ["xhigh", "medium"]
    with FakeServer(models=["live"], broken=True, model_metadata=lambda *_: {
        "supported_reasoning_levels": [{"effort": value} for value in values],
    }) as provider:
        (paths.home / "models.toml").write_text(
            f'[reported]\nurl = "{provider.url}"\ncontext_window = 65536\n'
            'api = "chat_completions"\nreports_reasoning_efforts = true\n',
        )
        (paths.home / "config.toml").write_text('model = "reported/live"\n')
        with browser_entry(paths, tmp_path, app, provider.url) as (_, url):
            browser(tmp_path, url=url, live_efforts=values)
        assert [(path, body) for path, _, body in provider.seen] == [("/v1/models", None)]


@pytest.mark.parametrize("command, explicit", [(False, False), (True, False), (False, True), (True, True)],
                         ids=["launch", "slash-model", "explicit-launch", "explicit-selection"])
def test_browser_model_override_checks_the_first_messages_effort(
    paths, tmp_path, command, explicit,
):
    with FakeServer(models=["thinking", "plain", "toggle"], reply="Default accepted.") as provider:
        (paths.home / "models.toml").write_text(
            f'[fixture]\nurl = "{provider.url}"\ncontext_window = 65536\n'
            'api = "chat_completions"\n'
            '[fixture.models.thinking]\nreasoning_efforts = ["high", "low"]\n'
            '[fixture.models.plain]\nreasoning_efforts = []\n'
            '[fixture.models.toggle]\nreasoning_efforts = []\n'
            'chat_thinking_field = "enable_thinking"\nthinking_toggle = true\n',
        )
        (paths.home / "config.toml").write_text(
            'model = "fixture/thinking"\nthinking_effort = "high"\n',
        )
        launch = {"view": "new"}
        if not command:
            launch["model"] = "fixture/plain"
            if explicit:
                launch["thinking_effort"] = "high"
        with browser_entry(paths, tmp_path, HERE.parents[2], provider.url) as (_, url):
            browser(tmp_path, url=f"{url}&{urlencode(launch)}",
                    draft_effort={"command": command, "explicit": explicit})
        [body] = [body for path, _, body in provider.seen if path == "/v1/chat/completions"]
        assert body["model"] == "plain" and "reasoning_effort" not in body


def test_browser_sol_high_and_tool_round_trip(paths, tmp_path, monkeypatch):
    app = Path(os.environ.get("ZERO_REPLY_APP", HERE.parents[2]))
    baseline = os.environ.get("ZERO_REPLY_BASELINE") == "1"
    for variable in servers.key_envs():
        monkeypatch.delenv(variable, raising=False)
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("https_proxy", "http://127.0.0.1:1")
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost,zero.localhost")
    marker = "marker-" + uuid4().hex
    (tmp_path / "proof.txt").write_text(marker + "\n")

    with FakeServer(models=[SOL], key=KEY, model_metadata=chat_metadata, answer_model=openai_reply) as openai:
        with FakeServer(models=["local"], reply="Chat route answered.") as chat:
            efforts = "" if baseline else 'chat_reasoning_efforts = ["none"]\n'
            (paths.home / "models.toml").write_text(
                f'[mine]\nurl = "{chat.url}"\ncontext_window = 65536\n'
                f'api = "chat_completions"\n{efforts}'
                '[ollama]\nurl = "http://127.0.0.1:1/v1"\n',
            )
            (paths.home / "config.toml").write_text('model = "mine/local"\n')
            if baseline:
                monkeypatch.setenv("OPENAI_API_KEY", KEY)
            else:
                seed_model_key("openai", KEY)
            with browser_entry(paths, tmp_path, app, openai.url) as (_, url):
                session = browser(tmp_path, url=url, baseline=baseline, marker=marker)
            if not baseline:
                with browser_entry(paths, tmp_path, app, openai.url) as (client, url):
                    browser(tmp_path, url=f"{url}#session={session}", marker=marker,
                            reopened=True)
                    assert OPAQUE not in json.dumps(client.read(session))
                    with pytest.raises(ProtocolError, match="no verified off effort"):
                        client.set(session, model=f"openai/{SOL}", thinking_effort="off")
                # Save a choice while the route offers it, then reopen with the original catalog.
                models = paths.home / "models.toml"
                original = models.read_text()
                models.write_text(original + f'[openai.models."{SOL}"]\nresponses_reasoning_efforts = ["off", "high"]\n')
                with browser_entry(paths, tmp_path, app, openai.url) as (client, _):
                    client.set(session, model=f"openai/{SOL}", thinking_effort="off")
                models.write_text(original)
                with browser_entry(paths, tmp_path, app, openai.url) as (client, url):
                    browser(tmp_path, url=f"{url}#session={session}", marker=marker,
                            stale=True)
                    assert not any(
                        (r.get("entry", {}).get("fields") or {}).get("text")
                        == "Do not submit with stale Off."
                        for r in client.read(session)["records"]
                    )
                    terminal = subprocess.run(
                        [os.environ.get("ZERO_REPLY_PYTHON", sys.executable),
                         "-I", "-c", TERMINAL, str(app), session, str(tmp_path)],
                        cwd=tmp_path, capture_output=True, text=True, timeout=45,
                    )
                    assert terminal.returncode == 0, terminal.stdout + terminal.stderr
                    print(terminal.stdout, end="")
                [body] = [body for path, _, body in chat.seen
                          if path == "/v1/chat/completions"]
                assert body["tools"] and "reasoning_effort" not in body
                assert any(r.get("role") == "tool" for r in body["messages"])
                assert OPAQUE not in json.dumps(body)
    calls = [(path, body) for path, _, body in openai.seen if body is not None]
    if baseline:
        [(path, body)] = calls
        assert path == "/v1/chat/completions"
        assert body["messages"][-1]["role"] == "user"
        assert body["messages"][-1]["content"].splitlines()[0] == "oi"
        assert body["reasoning_effort"] == "high" and body["tools"]
        print("Baseline: browser showed the loopback HTTP 400 for Sol High.")
    else:
        assert [path for path, _ in calls] == ["/v1/responses"] * 4
        print("Responses with High and tools: oi, read, result, reopened turn. "
              "The custom Chat route also answered.")
