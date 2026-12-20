"""Stateless replay and session cache keys at the real SDK transport."""

import json
from uuid import UUID, uuid5

import httpx2
import openai
import pytest

import assembly
from components.context.compaction import handoff_call
from components.model import connect, features, servers
from components.model.apis import chat_completions, google_interactions, responses
from core import entries
from core.llm import Draft
from server.main import build_runtime
from server.server import Server
from sessions.log import Log
from test_multimodal_delivery import PNG_BYTES, _att, _user
from test_siwc import (
    FALLBACK_MODEL, MODEL, activate_account, completed, install_account, make_kernel,
    response_message, use_kernel,
)


CACHE_NAMESPACE = UUID("5f7c2b3a-9d6e-4c4b-8a1f-7e9d2b6c4a10")
TOOL = {"type": "function", "function": {"name": "read_file", "parameters": {}}}
REPLAY_TYPES = {"message", "reasoning", "function_call"}


def assert_cache_key(sent, session_id):
    headers, body = sent
    assert body["store"] is False
    assert headers["x-openai-chatpass-test"] == "codex-direct"
    if session_id is None:
        assert "session_id" not in headers and "prompt_cache_key" not in body
    else:
        expected = str(uuid5(CACHE_NAMESPACE, session_id))
        assert headers["session_id"] == body["prompt_cache_key"] == expected


@pytest.fixture
def subscription(paths, monkeypatch):
    sent = []

    def provider(request):
        if request.url.path == "/v1/models":
            return httpx2.Response(200, json={"models": []})
        assert request.url.path == "/v1/responses"
        assert request.headers["Authorization"].startswith("Bearer fixture-")
        sent.append((request.headers, json.loads(request.content)))
        return completed('{"colour":"blue"}')

    kernel = make_kernel(transport=httpx2.MockTransport(provider))
    use_kernel(monkeypatch, kernel)
    install_account(kernel)
    monkeypatch.setattr(servers.Model, "_ask_count", lambda *_: servers.NONE)
    return kernel, sent


def test_server_turn_and_fork_use_distinct_cache_keys(subscription, paths, tmp_path):
    _, sent = subscription
    runtime = build_runtime(paths, model=MODEL, mcp_servers=None)
    try:
        zero = Server(runtime, paths)

        def turn(message_id, session=None):
            reply = zero.answer({
                "message": "session/submit", "text": "Say blue.", "id": message_id,
                "source": "cli", "mode": "full", "workspace": str(tmp_path),
                **({"session": session} if session else {}),
            })
            assert reply["ok"] and reply["admitted"], reply
            session = reply["session"]
            runtime.run_turn(session, runtime.store.next_queued(session))
            return session

        parent = turn("initial")
        assert_cache_key(sent[-1], parent)
        turn("followup", parent)
        assert_cache_key(sent[-1], parent)
        fork = zero.answer({"message": "session/fork", "session": parent})
        assert fork["ok"], fork
        child = turn("branched", fork["session"]["id"])
        assert_cache_key(sent[-1], child)
        assert child != parent and len(sent) == 3
    finally:
        runtime.stop()
        runtime.store.close()


def test_prepared_attachment_handoff_fallback_and_resume_share_cache_key(
    subscription, paths, tmp_path,
):
    _, sent = subscription
    info = {"workspace": str(tmp_path), "model": MODEL}
    sid = "original-session"
    log = Log(tmp_path / "independent-log-name.jsonl")
    image = tmp_path / "fixture.png"
    image.write_bytes(PNG_BYTES)
    conversation = (_user("Inspect this", _att(
        image, media_type="image/png", metadata={"width": 512, "height": 512},
    )),)
    with servers.make_client(MODEL, 5) as client:
        session = assembly.server_session(
            paths, sid, info, log, client=client, fallback_client=client,
            fallback_model=FALLBACK_MODEL,
        )
        prepared = session.model.prepare_request(conversation, [TOOL], tool_choice="none")
        expected = str(uuid5(CACHE_NAMESPACE, sid))
        assert prepared.body["prompt_cache_key"] == expected
        assert any(part.get("type") == "input_image" for item in prepared.body["input"]
                   if isinstance(item["content"], list) for part in item["content"]), prepared.plan
        session.model.call(conversation, [TOOL])
        session.tool_schemas = lambda: [TOOL]
        assert handoff_call(session, conversation, 100, prepared=prepared).content
        assert sent[-1][1]["tool_choice"] == "none"
        spare = session.fallback()
        assert spare.name == FALLBACK_MODEL
        spare.call(conversation, [TOOL])
        resumed = assembly.server_session(
            paths, sid, {**info, "_resuming": True, "_turn_model": FALLBACK_MODEL},
            Log(log.path), fallback_client=client,
        )
        assert resumed.model.name == FALLBACK_MODEL
        resumed.model.call(conversation, [TOOL])
        local = assembly.make_session(MODEL, workspace=tmp_path, client=client, log=log)
        local.model.call(conversation, [TOOL])
    assert len(sent) == 5
    for capture in sent[:4]:
        assert_cache_key(capture, sid)
    assert_cache_key(sent[-1], log.path.stem)


def test_sessionless_subscription_test_and_features_omit_cache_key(subscription):
    _, sent = subscription
    server, served = servers.resolve(MODEL, refresh=False)
    connect.test_call(server.reply_url, None, served, server.api, route=server)
    assert len(sent) == 1
    with servers.make_client(MODEL, 5, server=server) as client:
        features.measure(MODEL, server.api, client, served, 5, server=server)
    assert len(sent) > 1
    for capture in sent:
        assert_cache_key(capture, None)


@pytest.mark.parametrize("model", [
    "openai/prism-small", "openrouter/openai/prism-small", "google/aurora",
    "deepseek/swift",
])
def test_non_subscription_adapters_never_send_the_cache_key(paths, model, discovered):
    seen = []

    def transport(request):
        seen.append(request)
        return completed("Blue.")

    server, served = servers.resolve(model, refresh=False)
    conversation = (_user("Say blue."),)
    with httpx2.Client(transport=httpx2.MockTransport(transport)) as http:
        if server.api is google_interactions:
            client = google_interactions.make_client(server.reply_url, None, 5)
            client._http.close()
            client._http = http
        else:
            client = openai.OpenAI(base_url=server.reply_url, api_key="fixture", http_client=http)
        llm = servers.Model(model, client, timeout=5, resolved=(server, served), session_id="private")
        prepared = llm.prepare_request(conversation, [])
        assert "prompt_cache_key" not in prepared.body
        with llm.api.open_stream(client, served, conversation, **llm.request_options(encrypted=True)):
            request, = seen
    assert "session_id" not in request.headers
    assert "x-openai-chatpass-test" not in request.headers
    assert "prompt_cache_key" not in json.loads(request.content)
    for api in (chat_completions, google_interactions):
        assert "cache_session_id" not in api.request_options(None, cache_session_id="key")


@pytest.mark.parametrize("value", [None, 42, "", " \t"])
def test_blank_session_id_has_no_cache_key(value):
    assert servers.cache_session_id(value) is None


@pytest.mark.parametrize("encrypted", [False, True])
def test_incomplete_reasoning_is_dropped_without_mutating_the_entry(encrypted):
    reasoning_items = (
        {"id": "rs_valid", "encrypted_content": "ciphertext"},
        {"id": "rs_plain", "encrypted_content": " \t", "content": [{"text": "Reasoned."}]},
        {"id": "rs_summary", "summary": [{"text": "Summary."}]},
        {"id": "rs_incomplete", "encrypted_content": 123, "content": [{"text": " \t"}]},
        {"id": "rs_empty", "content": [{"type": "reasoning_text"}], "summary": []},
    )
    reply = entries.make("assistant_reply", origin="model", entries=tuple(
        entries.make("provider_item", fields={"route": "fixture", "kind": "response_item",
                                              "item": {"type": "reasoning", **item}})
        for item in reasoning_items
    ))
    before = reply.to_dict()
    items = responses.response_items(reply, "fixture", None, (), encrypted_reasoning=encrypted)
    assert len(items) == (1 if encrypted else 3)
    assert items[0]["encrypted_content"] == "ciphertext"
    assert all("id" not in item for item in items)
    assert reply.to_dict() == before


def test_early_encrypted_reasoning_survives_a_blank_done_item():
    draft = Draft()
    item = {"type": "reasoning", "id": "rs_early", "summary": []}
    responses.remember_item(draft, 0, {**item, "encrypted_content": "early-token"}, done=False)
    responses.remember_item(draft, 0, {**item, "encrypted_content": " "})
    replayed, = responses.response_items(draft.entry(route="fixture"), "fixture", None, (),
                                         encrypted_reasoning=True)
    assert replayed["encrypted_content"] == "early-token" and "id" not in replayed


@pytest.mark.parametrize("route_name", ["openai", "openai_chatgpt", "openrouter", "compat"])
def test_stateless_replay_preserves_valid_items_after_disk_reload(subscription, tmp_path, route_name, discovered):
    kernel, _ = subscription
    model = {
        "openai": "openai/prism-small", "openai_chatgpt": MODEL,
        "openrouter": "openrouter/openai/prism-small", "compat": "compat/test-model",
    }[route_name]
    if route_name == "compat":
        served = "test-model"
        server = servers.ModelServer(route_name, {
            "url": "https://compat.example.test/v1", "api": "responses", "context_window": 8192,
        }, served, refresh=False)
    else:
        server, served = servers.resolve(model, refresh=False)
    sent = []
    text = "I will read."
    message = response_message(text)
    message["content"][0]["id"] = "nested-annotation-id"
    call = {"type": "function_call", "id": "fc_minted", "call_id": "call_local",
            "name": "read_file", "arguments": "{}"}
    if server.tool_namespace:
        call["namespace"] = server.tool_namespace
    output = [message, call, {"type": "reasoning", "id": "rs_encrypted", "summary": [],
                             "encrypted_content": "sealed-reasoning"}]
    if server.replays_response_items:
        output += [
            {"type": "reasoning", "id": "rs_plain", "encrypted_content": " \t",
             "summary": [{"type": "summary_text", "text": "Plain reasoning."}]},
            {"type": "reasoning", "id": "rs_incomplete", "encrypted_content": " \t",
             "summary": [{"type": "summary_text", "text": " \t"}]},
        ]

    def transport(request):
        sent.append(json.loads(request.content))
        return completed(text, output) if len(sent) == 1 else completed("Done.")

    conversation = (_user("Read a file."),)
    with httpx2.Client(transport=httpx2.MockTransport(transport)) as http:
        client = openai.OpenAI(base_url=server.reply_url, api_key="fixture", http_client=http)
        if server.uses_oauth:
            client.oauth_registration_id = kernel.active_id()
        llm = servers.Model(model, client, timeout=5, resolved=(server, served))
        reply = llm.call(conversation, [TOOL])
        log = Log(tmp_path / "replay.jsonl")
        log.append("session", model=model, mode="full")
        log.append("assistant", entry=reply.entry)
        original = log.path.read_bytes()
        restored = Log(log.path).last_record().entry
        assert b'rs_encrypted' in original
        assert (b'fc_minted' in original) is server.replays_response_items
        history = (*conversation, restored, entries.make(
            "tool_result", origin="tool", fields={"call": "call_local", "result": "Read result"},
            links=(entries.Link("answers", "call_local"),),
        ))
        llm.call(history, [TOOL])
        if server.uses_oauth:
            first = kernel.active_id()
            install_account(kernel, subject="other-account")
            client.oauth_registration_id = kernel.active_id()
            llm.call(history, [TOOL])
            activate_account(kernel, first)
            assert all(item.get("encrypted_content") != "sealed-reasoning"
                       for item in sent[-1]["input"])
        else:
            foreign = responses.request(served, history, route="another-route", tools=[TOOL])
            assert all(item.get("encrypted_content") != "sealed-reasoning" for item in foreign["input"])
        assert log.path.read_bytes() == original

    replayed = [item for item in sent[1]["input"] if item["type"] in REPLAY_TYPES]
    assert sent[1]["store"] is False
    assert {item["type"] for item in replayed} == REPLAY_TYPES
    assert all("id" not in item for item in replayed)
    assert [item["call_id"] for item in replayed if item["type"] == "function_call"] == ["call_local"]
    native = next(item for item in replayed if item.get("role") == "assistant")
    if server.replays_response_items:
        assert native["content"][0]["id"] == "nested-annotation-id"
    thoughts = [item for item in replayed if item["type"] == "reasoning"]
    assert thoughts[0]["encrypted_content"] == "sealed-reasoning"
    assert len(thoughts) == (1 if server.replays_encrypted_reasoning else 2)
