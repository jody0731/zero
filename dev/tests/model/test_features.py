"""What a model honours of its API's features, measured by a small
request each (model/features.py), kept in ZERO's state, and used: a value a
model doesn't honour is kept and not sent; a structured request goes strict,
else JSON mode. The model servers are fake ones on localhost."""

from helpers import wire_entries
import json
from hashlib import sha256

import httpx2
import pytest
from fake_server import FakeServer
from openai import OpenAI

import paths
from components.model import features, servers
from components.model.apis import chat_completions, responses
from components.model.service import ModelService
from components.model.servers import Model
from dev.evalkit.scripted import ScriptedModel

ALL = {"strict_json": True, "json_mode": True, "prefill_progress": False}


def measured(api, **honours):
    with FakeServer(**honours) as server:
        client = OpenAI(base_url=server.url, api_key="x", max_retries=0)
        row = features.measure("mine/small", api, client, "small", timeout=5)
    return row, server


@pytest.mark.parametrize("api", [chat_completions, responses])
def test_a_server_that_honours_everything_measures_so(api):
    row, server = measured(api, thinks="asked", structured=True)
    assert row["api"] == api.NAME and row["features"] == ALL
    # A small call each, capped; prompt progress is the Chat Completions
    # API's alone (llama.cpp's field)
    bodies = [seen[2] for seen in server.seen]
    assert len(bodies) == (3 if api is chat_completions else 2)
    capped = ("max_completion_tokens" if api is chat_completions
              else "max_output_tokens")
    assert all(body[capped] == features.OUTPUT_TOKENS for body in bodies)


def test_json_the_server_doesnt_hold_to_is_not_honoured():
    # Asked for JSON, it answers in words
    row, _ = measured(responses, thinks="asked")
    assert row["features"]["strict_json"] is False
    assert row["features"]["json_mode"] is False


def test_a_field_the_server_refuses_is_not_honoured():
    row, _ = measured(chat_completions, thinks="asked", structured=True,
                      refuse={"response_format"})
    assert row["features"] == {**ALL, "strict_json": False,
                               "json_mode": False}


def test_prompt_progress_is_measured_by_the_chunks_that_come_back():
    row, server = measured(chat_completions, thinks="asked", structured=True,
                           progress=True)
    assert row["features"]["prefill_progress"] is True
    assert server.seen[-1][2]["return_progress"] is True


def test_prompt_progress_is_sent_only_to_a_model_measured_to_honour_it():
    with FakeServer(progress=True) as server:
        paths.models_file().write_text(
            f'[mine]\nurl = "{server.url}"\ncontext_window = 4096\n'
            'api = "chat_completions"\n',
        )
        model = Model("mine/small", timeout=5)
        model.call(wire_entries([{"role": "user", "content": "hi"}]), [])
        assert "return_progress" not in server.seen[-1][2]
        features.measure("mine/small", chat_completions, model.client, "small",
                         timeout=5, server=model.server)
        model.call(wire_entries([{"role": "user", "content": "hi"}]), [])
        assert server.seen[-1][2]["return_progress"] is True


def test_a_server_that_cant_be_asked_keeps_nothing():
    with FakeServer(broken=True) as server:
        client = OpenAI(base_url=server.url, api_key="x", max_retries=0)
        with pytest.raises(features.FeatureError):
            features.measure("mine/small", chat_completions, client, "small",
                             timeout=5)
    assert not features.features_file().exists()


def test_the_record_is_kept_per_model_and_api():
    measured(chat_completions, thinks="always", structured=True)
    kept = json.loads(features.features_file().read_text())
    [row] = kept["models"]["mine/small"]
    assert row["api"] == "chat_completions"
    assert features.honoured("mine/small", chat_completions,
                             "strict_json") is True
    # Switched to another API: never measured there
    assert features.honoured("mine/small", responses, "strict_json") is None
    assert features.honoured("other/m", chat_completions, "json_mode") is None


def keep(model, **found):
    features.save_record(model, {"api": "chat_completions", "measured_at": "now",
                                 "features": {**ALL, **found}})


def test_unversioned_measurements_have_no_current_evidence():
    path = features.features_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"m": {"api": "chat_completions",
                                      "measured": "then", "features": ALL}}))
    assert features.record("m", chat_completions) is None


def test_unscoped_old_measurement_does_not_suppress_a_choice():
    keep("orchid:9b", strict_json=False)
    model = ScriptedModel([{"content": "a"}, {"content": "b"}])
    off = Model("orchid:9b", model, timeout=5, effort="off")
    off.call(wire_entries([{"role": "user", "content": "q"}]), [])
    high = Model("orchid:9b", model, timeout=5, effort="high")
    high.call(wire_entries([{"role": "user", "content": "q"}]), [])
    assert model.options[0]["reasoning_effort"] == "off"
    assert off.effort == "off"
    assert model.options[1]["reasoning_effort"] == "high"


def test_never_measured_sends_the_standard_field():
    model = ScriptedModel([{"content": "a"}])
    Model("orchid:9b", model, timeout=5, effort="off").call(
        wire_entries([{"role": "user", "content": "q"}]), [])
    assert model.options[0]["reasoning_effort"] == "off"


def test_session_sends_its_native_effort(discovered):
    reply = ScriptedModel([{"content": "Done."}])
    tool = {"type": "function", "function": {"name": "read_file"}}
    Model("openai/prism-small", reply, timeout=5, effort="xhigh").call(
        wire_entries([{"role": "user", "content": "test"}]), [tool],
    )
    assert reply.options[0]["reasoning"] == {"effort": "xhigh", "summary": "auto"}
    assert reply.options[0]["include"] == ["reasoning.encrypted_content"]
    assert reply.apis == ["responses"]


def test_json_goes_strict_else_json_mode_else_nothing():
    schema = {"name": "verdict", "schema": {}}
    api = chat_completions
    assert features.json_request("m1", api, schema) == {"json_schema": schema}
    keep("m1", strict_json=False)
    assert features.json_request("m1", api, schema) == {"json_mode": True}
    keep("m1", strict_json=False, json_mode=False)
    assert features.json_request("m1", api, schema) == {}


def test_model_features_is_passive_until_explicitly_measured(discovered):
    with FakeServer(thinks="asked", structured=True) as server:
        paths.models_file().write_text(
            f'[mine]\nurl = "{server.url}"\ncontext_window = 4096\n'
            'api = "chat_completions"\n',
        )
        service = ModelService(config=lambda: {"model": None})
        reply = service.features_message({"model": "mine/small"})
        assert reply["ok"], reply
        assert reply["api"] == "chat_completions"
        assert all(result is None for result in reply["features"].values())
        assert server.seen == []
        tested = service.features_message({"model": "mine/small", "test": True,
                                           "thinking_effort": "medium"})
        assert tested["features"] == ALL
        assert tested["thinking_effort"]["values"] == ["medium"]
        assert len(server.seen) == 4
        again = service.features_message({"model": "mine/small"})
        assert again == tested and len(server.seen) == 4


def test_model_features_says_why_it_couldnt():
    # Ollama with no window: it can't be reached as set
    paths.models_file().unlink()
    service = ModelService(config=lambda: {"model": None})
    reply = service.features_message({"model": "orchid:9b", "test": True})
    assert not reply["ok"] and "context_window" in reply["error"]
    assert not service.features_message({})["ok"]


def test_reading_uncached_features_never_calls_the_model(monkeypatch):
    monkeypatch.setattr(features, "record", lambda *args, **kwargs: None)
    monkeypatch.setattr(servers, "make_client", lambda *args, **kwargs: pytest.fail(
        "reading capabilities made a model call"))
    service = ModelService()
    reply = service.features_message({"model": "deepseek/swift",
                                      "cached_only": True})
    assert reply["ok"] and reply["measured_at"] is None
    assert all(value is None for value in reply["features"].values())


def test_measurement_keeps_each_tools_context_and_the_literal_tested(monkeypatch):
    from types import SimpleNamespace

    from components.model.servers import ModelServer
    from core.llm import ModelHTTPError

    route = ModelServer("fixture", {"url": "https://fixture.invalid/v1"}, "m", refresh=False)
    requests = []

    def probe(api, client, name, conversation, **options):
        if effort := options.get("effort"):
            requests.append((effort, options.get("tools")))
        if options.get("effort") == "medium" and options.get("tools"):
            raise ModelHTTPError(400, body={
                "error": {"param": "reasoning.effort", "message": "Unsupported effort with tools."},
            })
        return SimpleNamespace(content='{"colour":"red"}', prefill_progress=False)

    monkeypatch.setattr(features, "complete", probe)
    name = "fixture/m"
    for tools, effort in ((False, "medium"), (True, "medium"), (True, "xhigh")):
        features.measure(name, route.api, None, "m", 2, server=route,
                         tools=tools, effort=effort)
    free = features.effort_capability(name, route)
    equipped = features.effort_capability(name, route, tools=True)
    assert free["values"] == ["medium"] and free["evidence"] == {"medium": True}
    assert equipped["values"] == ["xhigh"] and equipped["evidence"] == {
        "medium": False, "xhigh": True,
    }
    assert equipped["status"] == "verified_values" and not equipped["exhaustive"]
    assert requests == [("medium", None), ("medium", [features.probe_tool()]),
                        ("xhigh", [features.probe_tool()])]


@pytest.mark.parametrize("status, reason", [
    (401, "Invalid credentials"),
    (429, "Quota exceeded"),
    (400, "Invalid input content"),
])
def test_failed_probes_do_not_certify_absence(monkeypatch, status, reason):
    from components.model.servers import ModelServer
    from core.llm import ModelHTTPError

    route = ModelServer("fixture", {"url": "https://fixture.invalid/v1"}, "m", refresh=False)

    def probe(*args, **kwargs):
        raise ModelHTTPError(status, provider_message=reason)

    monkeypatch.setattr(features, "complete", probe)
    with pytest.raises(features.FeatureError):
        features.measure("fixture/m", route.api, None, "m", 2, server=route,
                         tools=True, effort="medium")
    report = features.effort_capability("fixture/m", route, tools=True)
    assert report["status"] == "unknown" and report["evidence"] == {}


@pytest.mark.parametrize("version", [1, 2, 3, 4])
def test_obsolete_formats_expire_and_new_measurements_bind_to_the_exact_route(version):
    from test_siwc import event_stream

    model_name = "ollama/fixture-model"
    url = "http://localhost:11434/v1"
    paths.models_file().write_text('[ollama]\napi = "chat_completions"\ncontext_window = 4096\n')
    address = ("ollama", url, "chat_completions", model_name)
    legacy_route = sha256(json.dumps(address).encode()).hexdigest()
    observed = {"strict_json": False, "json_mode": True, "prefill_progress": True}
    row = {"route": legacy_route, "api": "chat_completions", "features": observed}
    if version == 1:
        row["features"] = {**observed, "thinking_on": True}
    else:
        row.update(efforts={"high": True}, tool_efforts={"xhigh": True})
    path = features.features_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"file_format": version, "models": {model_name: row}}))
    resolved = servers.resolve(model_name, refresh=False, check_endpoint=False)
    server, _ = resolved
    assert features.records() == {}
    features.save_record(model_name, {
        "route": server.feature_route(server.connection_key()),
        "api": "chat_completions", "features": observed,
    })
    sent = []
    reject_probe = False

    def provider(request):
        body = json.loads(request.content)
        sent.append(body)
        if reject_probe:
            if body.get("reasoning_effort") == "xhigh":
                assert body["tools"] and body["tool_choice"] == "none"
                return httpx2.Response(400 if version == 1 else 422, json={"error": {
                    "param": "reasoning_effort", "message": "Unsupported reasoning effort.",
                }})
            assert body["response_format"]["type"] == "json_schema"
            return httpx2.Response(503, json={"error": {"message": "Fixture unavailable."}})
        return event_stream({
            "id": "chunk", "object": "chat.completion.chunk", "model": model_name,
            "choices": [{"index": 0, "finish_reason": "stop",
                         "delta": {"content": '{"decision":"allow"}'}}],
        })

    def client(key):
        return OpenAI(base_url=url, api_key=key, max_retries=0,
                      http_client=httpx2.Client(transport=httpx2.MockTransport(provider)))

    with client(servers.NO_KEY) as keyless, client("fixture-key") as keyed:
        model = Model(model_name, keyless, timeout=2, resolved=resolved)
        assert model.json_request(features.SCHEMA) == {"json_mode": True}
        assert features.effort_capability(model_name, server)["evidence"] == {}
        assert features.effort_capability(model_name, server, tools=True)["evidence"] == {}
        request = {"model": model_name, "cached_only": True}
        assert ModelService().features_message(request)["features"] == observed
        reject_probe = True
        with pytest.raises(features.FeatureError, match="HTTP 503"):
            features.measure(model_name, server.api, keyless, resolved[1], timeout=2,
                             server=server, tools=True, effort="xhigh")
        reject_probe = False
        cached = ModelService().features_message({**request, "tools": True})
        assert cached["thinking_effort"]["evidence"] == {"xhigh": False}
        assert cached["features"] == observed
        assert model.json_request(features.SCHEMA) == {"json_mode": True}
        model.call(wire_entries([{"role": "user", "content": "Hello"}]), [])
        assert sent[-1]["return_progress"] is True

        keep("other")
        assert json.loads(path.read_text())["file_format"] == features.FILE_FORMAT
        assert model.json_request(features.SCHEMA) == {"json_mode": True}
        keyed_model = Model(model_name, keyed, timeout=2, resolved=resolved)
        assert keyed_model.json_request(features.SCHEMA) == {"json_schema": features.SCHEMA}
        keyed_model.call(wire_entries([{"role": "user", "content": "Hello"}]), [])
        assert "return_progress" not in sent[-1]

        paths.models_file().write_text(
            '[ollama]\napi = "chat_completions"\ncontext_window = 4096\n'
            'url = "http://localhost:11435/v1"\n',
        )
        assert ModelService().features_message(request)["features"] == dict.fromkeys(observed)


def test_effort_evidence_follows_the_paid_credential(monkeypatch):
    from first_party import discover
    from test_siwc import completed

    model = "openai/prism-small"
    tested = []

    def provider(request):
        key = request.headers["Authorization"]
        body = json.loads(request.content)
        if body.get("tools"):
            tested.append(key)
            if key == "Bearer fixture-key-a":
                return httpx2.Response(400, json={"error": {
                    "param": "reasoning.effort", "message": "Unsupported reasoning effort.",
                }})
        return completed('{"colour":"red"}')

    def make_client(url, key, timeout):
        return OpenAI(base_url=url, api_key=key, timeout=timeout, max_retries=0,
                      http_client=httpx2.Client(transport=httpx2.MockTransport(provider)))

    monkeypatch.setattr(responses, "make_client", make_client)
    monkeypatch.setenv("OPENAI_API_KEY", "fixture-key-a")
    discover("openai")
    route, _ = servers.resolve(model, refresh=False)
    service = ModelService()
    request = {"model": model, "tools": True, "cached_only": True}
    probe = {**request, "test": True, "cached_only": False, "thinking_effort": "xhigh"}

    rejected = service.features_message(probe)["thinking_effort"]
    assert rejected["evidence"] == {"xhigh": False} and "xhigh" not in rejected["values"]
    monkeypatch.setenv("OPENAI_API_KEY", "fixture-key-b")
    discover("openai")
    unprobed = service.features_message(request)["thinking_effort"]
    assert unprobed["evidence"] == {} and "xhigh" in unprobed["values"]
    assert service.features_message(probe)["thinking_effort"]["evidence"] == {"xhigh": True}
    assert features.effort_capability(model, route, tools=True)["evidence"] == {"xhigh": True}

    monkeypatch.setenv("OPENAI_API_KEY", "fixture-key-a")
    assert service.features_message(request)["thinking_effort"] == rejected
    assert features.effort_capability(model, route, tools=True) == rejected
    monkeypatch.setenv("OPENAI_API_KEY", "fixture-key-b")
    assert service.features_message(request)["thinking_effort"]["evidence"] == {"xhigh": True}
    assert tested == ["Bearer fixture-key-a", "Bearer fixture-key-b"]
    assert "fixture-key-" not in features.features_file().read_text()


def test_connection_evidence_without_an_expiry_is_replaced_then_merged():
    path = features.features_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    route = "paid-route"
    row = {"api": responses.NAME, "route": route, "features": ALL,
           "tool_efforts": {"xhigh": True}}
    path.write_text(json.dumps({"file_format": 3, "models": {"m": [row]}}))
    assert features.record("m", responses, route=route) is None
    features.save_record("m", row)
    assert features.record("m", responses, route=route)["tool_efforts"] == {"xhigh": True}
    features.save_record("m", {**row, "tool_efforts": {"high": True}})
    assert json.loads(path.read_text())["file_format"] == features.FILE_FORMAT
    assert features.record("m", responses, route=route)["tool_efforts"] == {
        "high": True, "xhigh": True,
    }


def test_json_mode_probe_names_json_in_user_input(monkeypatch):
    from types import SimpleNamespace

    seen = []

    def probe(api, client, model, conversation, **request):
        seen.append((conversation, request))
        return SimpleNamespace(
            content='{"colour": "red"}' if request.get("json_schema") else '{"ok": true}',
            prefill_progress=False,
        )

    monkeypatch.setattr(features, "complete", probe)
    row = features.measure("openai_chatgpt/m", chat_completions, None, "m", 2)
    assert row["features"]["json_mode"] is True
    json_calls = [conv for conv, req in seen if req.get("json_mode")]
    assert len(json_calls) == 1
    user_texts = [entry.get("text", "") for entry in json_calls[0]
                  if entry.origin == "user"]
    assert any("json" in text.lower() for text in user_texts)


def test_null_directory_data_cannot_erase_a_verified_roster():
    from components.model.providers.source import items
    from core.llm import ModelConnectionError

    with pytest.raises(ModelConnectionError, match="Missing model list"):
        items({"data": None}, "data")


def test_concurrent_feature_writes_and_invalidation_keep_each_route():
    from concurrent.futures import ThreadPoolExecutor

    def record(i):
        features.save_record(f"demo/{i}", {"api": "responses", "features": {"strict_json": True}})
        features.invalidate_cache()
        assert features.records()[f"demo/{i}"][0]["features"]["strict_json"]

    with ThreadPoolExecutor(6) as workers:
        list(workers.map(record, range(12)))
    assert set(features.records()) == {f"demo/{i}" for i in range(12)}


def test_pruning_newer_routes_cannot_revive_a_revoked_inflight_effort(monkeypatch):
    from types import SimpleNamespace

    server = servers.ModelServer("fixture", {"url": "https://fixture.invalid/v1"}, "m", refresh=False)
    name = "fixture/m"
    route = server.feature_route(server.connection_key())
    def probe(*args, **kwargs):
        if kwargs.get("effort") == "high":
            features.invalidate_effort(name, server.api, route, "high", tools=True)
            for number in range(2 * features.RECENT_ROUTES):
                features.save_record(name, {"api": server.api.NAME, "route": str(number),
                                            "features": {"strict_json": True}})
        return SimpleNamespace(content='{"colour":"red"}', prefill_progress=False)

    monkeypatch.setattr(features, "complete", probe)
    features.measure(name, server.api, None, "m", 2, server=server, tools=True, effort="high")
    saved = features.record(name, server.api, route=route)
    assert "high" not in saved["tool_efforts"]
    assert saved["effort_revocations"]["tool_efforts"]["high"] == 1
