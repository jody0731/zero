"""Failed requests through the real SDK, adapters, session and app protocol."""

import json
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import pytest
from credential_fixtures import seed_model_key
from fake_server import FakeServer

import paths as home_paths
from client.connection import Connection, NotRunning, ProtocolError, request
from conftest import _strict_validator
from protocol import entries as wire_entries, version

KEY = "fixture-credential-for-model-requests"
ERROR = {"code": "provider_rejection", "message": f"Rejected key {KEY}"}
OPERATION = "generate_reply"
SERVER = Path(__file__).resolve().parents[3] / "server" / "main.py"


@contextmanager
def serve_zero(paths, provider, api, *, fallback=None, retries=0, silence=5):
    config = (
        'model = "fixture/small"\n'
        f'model_retries = {retries}\nmodel_retry_seconds = 0.05\n'
        f'model_silence_seconds = {silence}\n'
    )
    models = (
        '[fixture]\ntitle = "Fixture Server"\ncontext_window = 65536\n'
        f'url = "{provider.url}"\napi = "{api}"\n'
    )
    if fallback:
        models += f'[spare]\nurl = "{fallback.url}"\ncontext_window = 65536\n'
        config += 'fallback_model = "spare/small"\n'
    (paths.home / "config.toml").write_text(config)
    (paths.home / "models.toml").write_text(models)
    seed_model_key("fixture", KEY, provider.url)
    with (paths.home / "server-test.log").open("w") as output:
        with subprocess.Popen(
            [sys.executable, "-B", str(SERVER)], cwd=paths.home, stdout=output,
            stderr=subprocess.STDOUT,
        ) as server:
            try:
                connection = Connection(paths)
                deadline = time.monotonic() + 10
                while True:
                    try:
                        connection.hello()
                        break
                    except NotRunning:
                        assert server.poll() is None and time.monotonic() < deadline
                        time.sleep(0.05)
                yield connection
            finally:
                server.terminate()
                server.wait(timeout=15)


def failed_stream(handler, body, *, responses, timeout=None, partial=True):
    handler.send_response(200)
    handler.send_header("Content-Type", "text/event-stream")
    handler.end_headers()
    if responses:
        number = iter(range(2))
        if partial:
            handler.typed("response.output_text.delta", number, delta="Partial",
                          output_index=0, item_id="msg_1", content_index=0, logprobs=[])
        handler.typed("response.failed", number, response={"error": ERROR})
    else:
        handler.chunk(body, {"content": "Partial"}, None)
        if timeout is None:
            handler.event({"error": ERROR})
        else:
            timeout.wait(5)
    return True


def turn_events(connection, workspace):
    session = connection.send("Please answer.", workspace=str(workspace))["session"]
    events = []
    with connection.watch(session) as watch:
        for event in watch:
            events.append(event)
            if "settled" in event:
                break
    return session, events


@pytest.mark.parametrize(
    "api, phase, status, action",
    [
        ("responses", "http", 429, "retry"),
        ("chat_completions", "http", 403, "stop"),
        ("responses", "pre_output", None, "fallback"),
        ("responses", "stream", None, "stop"),
        ("chat_completions", "stream", None, "stop"),
    ],
)
def test_provider_failures_reach_the_protocol(paths, tmp_path, api, phase,
                                              status, action):
    attempted = []

    def fail_once(handler, body):
        attempted.append(handler.path)
        if len(attempted) > 1:
            return False
        if phase != "http":
            return failed_stream(handler, body, responses=api == "responses", partial=phase == "stream")
        handler.answer(status, {} if status == 429 else {"error": ERROR})
        return True

    with FakeServer(answer_model=fail_once, key=KEY) as provider:
        with FakeServer() as fallback:
            with serve_zero(
                paths, provider, api, retries=int(action == "retry"),
                fallback=fallback if phase != "http" else None,
            ) as connection:
                session, events = turn_events(connection, tmp_path)
                read = request(paths.socket, {
                    "message": "session/read", "session": session,
                    "protocol": version.PROTOCOL,
                })

    records = [event["record"] for event in events if "record" in event]
    failures = [
        record for record in records
        if wire_entries.model_failure(record) is not None
    ]
    assert len(failures) == 1
    record = failures[0]
    detail = wire_entries.model_failure(record)
    assert (detail["operation"], detail["server"], detail["server_title"]) == (
        OPERATION, "fixture", "Fixture Server",
    )
    assert detail["next_action"] == action
    assert detail.get("http_status") == status
    if status == 429:
        assert not {"provider_code", "provider_message", "observation"} & detail.keys()
    else:
        assert detail["provider_code"] == ERROR["code"]
        assert detail["provider_message"] == f"Rejected key {KEY}"
    assert wire_entries.entry_type(record) == {
        "retry": "sessions/retry",
        "fallback": "sessions/harness_note",
        "stop": "sessions/turn_end",
    }[action]
    _strict_validator("record").validate(record)
    assert record in read["records"]
    if phase == "stream":
        assert not fallback.seen
    if action == "fallback":
        assert wire_entries.field(record, "kind") == "fallback"
        assert record.get("audience") is None
        assert detail["fallback"] == "spare/small"
        assert len([seen for seen in fallback.seen if seen[2]
                    and seen[2].get("stream")]) == 1
    assert wire_entries.field(records[-1], "outcome") == (
        "model_error" if action == "stop" else "answered"
    )
    path = "/v1/responses" if api == "responses" else "/v1/chat/completions"
    assert attempted == [path] * (2 if action == "retry" else 1)
    for text in (
        json.dumps(events), json.dumps(read),
        (paths.sessions / f"{session}.jsonl").read_text(),
    ):
        assert (KEY in text) is (status != 429)
    assert KEY not in (paths.home / "server-test.log").read_text()


def test_mid_stream_silence_reports_the_local_timeout(paths, tmp_path):
    release = threading.Event()

    def stall(handler, body):
        return failed_stream(handler, body, responses=False, timeout=release)

    with FakeServer(answer_model=stall, key=KEY) as provider:
        try:
            with serve_zero(
                paths, provider, "chat_completions", silence=1,
            ) as connection:
                _, events = turn_events(connection, tmp_path)
        finally:
            release.set()

    record = next(
        e["record"] for e in events
        if wire_entries.field(e.get("record"), "outcome")
    )
    detail = wire_entries.model_failure(record)
    assert detail["operation"] == OPERATION and detail["next_action"] == "stop"
    assert detail["observation"] in (
        "the model went silent for 1 s", "ZERO reached its request timeout.",
    )
    assert not {"http_status", "provider_code", "provider_message"} & detail.keys()


@pytest.mark.parametrize("api", ["chat_completions", "responses"])
def test_explicit_test_reports_its_operation_without_saving(paths, api):
    def reject(handler, body):
        handler.answer(403, {"error": ERROR})
        return True

    with FakeServer(answer_model=reject, key=KEY) as provider:
        with serve_zero(paths, provider, api) as connection:
            files = [
                paths.home / "models.toml",
                home_paths.auth_file(paths.home),
                home_paths.auth_local_file(paths.home),
            ]
            before = [file.read_bytes() for file in files]
            with pytest.raises(ProtocolError) as error:
                connection.test_model("fixture", "small")
            report = error.value.model_failure
            assert report["operation"] == "test_model"
            assert report["next_action"] == "stop" and report["http_status"] == 403
            assert report["provider_message"] == f"Rejected key {KEY}"
            assert report["provider_code"] == ERROR["code"]
            assert KEY in str(error.value)
            assert [file.read_bytes() for file in files] == before
            assert connection.servers()["default"] == "fixture/small"
    assert len(provider.seen) == 1
    assert provider.seen[0][2]["stream"] is True


def wait_for_gate(path):
    limit = time.monotonic() + 20
    while not path.exists() and time.monotonic() < limit:
        time.sleep(0.03)


@pytest.fixture
def live_model_failures(paths, tmp_path):
    """Let each app see the next action while the next request is still pending."""
    retry = tmp_path / "retry"
    fallback = tmp_path / "fallback"
    attempts = []

    def fail(handler, body):
        attempts.append(handler.path)
        if len(attempts) == 1:
            handler.answer(429, {})
        else:
            wait_for_gate(retry)
            return failed_stream(handler, body, responses=True, partial=False)
        return True

    def answer(handler, body):
        wait_for_gate(fallback)
        return False

    with FakeServer(answer_model=fail, key=KEY) as primary:
        with FakeServer(answer_model=answer, reply="Fallback answered.") as spare:
            with serve_zero(
                paths, primary, "responses", fallback=spare, retries=1, silence=30,
            ) as connection:
                try:
                    yield connection, retry, fallback
                finally:
                    retry.touch()
                    fallback.touch()
    assert attempts == ["/v1/responses"] * 2
    assert [path for path, _, body in spare.seen if body and body.get("stream")] == [
        "/v1/responses",
    ]


def test_terminal_shows_model_failure_actions_and_details(
    live_model_failures, tmp_path, monkeypatch,
):
    from apps.tui import app as terminal
    from apps.tui.widgets import ModelFailureView, ModelRetry, Plain
    from test_tui import drive, shown, until
    from textual.widgets import Collapsible

    monkeypatch.setattr(terminal, "desktop_theme", lambda: "zero-dark")
    connection, retry, fallback = live_model_failures
    app = terminal.ZeroApp(connection, str(tmp_path), defaults=connection.hello())

    async def steps(pilot):
        async def details(index, action, *expected):
            # The failure view enters the tree before its children mount.
            await until(
                pilot, lambda: len(app.view.query("ModelFailureView .failed")) > index
                and len(app.view.query("ModelFailureView CollapsibleTitle")) > index,
            )
            block = app.view.query(ModelFailureView)[index]
            assert "Model request failed · Fixture Server" in shown(
                block.query_one(".failed")
            )
            assert any(action in shown(label) for label in block.query(Plain))
            fold = block.query_one(Collapsible)
            assert fold.collapsed
            fold.query_one("CollapsibleTitle").focus()
            await pilot.press("enter")
            assert not fold.collapsed
            text = shown(fold.query_one(Plain))
            assert "Generate reply" in text
            assert all(line in text for line in expected)

        await pilot.press(*"Please answer.", "enter")
        await until(pilot, lambda: app.view.query("ModelRetry CollapsibleTitle"))
        attempt = app.view.query_one(ModelRetry)
        assert attempt.title == "Retrying Fixture Server…" and attempt.collapsed
        assert not app.view.query(ModelFailureView)
        attempt.query_one("CollapsibleTitle").focus()
        await pilot.press("enter")
        assert not attempt.collapsed
        assert "Generate reply\nHTTP 429" in shown(attempt.query_one(Plain))
        retry.touch()
        await details(0, "Using fallback · spare/small", ERROR["code"],
                      f"Rejected key {KEY}")
        assert attempt.title == "Fixture Server · 1 retry" and not attempt.display
        assert app.client.running
        fallback.touch()
        await until(pilot, lambda: app.client.last_reply == "Fallback answered.")
        await pilot.press("ctrl+t")
        assert attempt.display and "Recovered" not in attempt.title
        assert "HTTP 429" in shown(attempt.query_one(Plain))
        await pilot.press("ctrl+d")

    drive(app, steps)
