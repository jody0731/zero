"""The model endpoint, exact effort and tool contract, without upstream calls."""

import pytest

import paths
from core import entries
from core.llm import UnsupportedModelRequest
from helpers import assistant_entry
from components.model import directory, features, servers
from components.model.apis import chat_completions, responses
from components.model.service import ModelService


READ_SERVER_VERSION = directory.read_server_version


def selected(model):
    entries = servers.table()
    name, identifier = servers.model_address(model, entries)
    return servers.ModelServer(name, entries[name], identifier, refresh=False)


@pytest.mark.parametrize("model,api", [
    ("openai/prism", "responses"),
    ("openai/plain-chat", "responses"),
    ("openai/special-search-api", "chat_completions"),
    ("deepseek/swift", "responses"),
    ("google/cloud-preview", "google_interactions"),
    ("qwen/orchid-max", "responses"),
    ("qwen/orchid-max-2026-06-08", "responses"),
    ("qwen/orchid-plus", "responses"),
    ("qwen/orchid-unknown-account-model", "responses"),
    ("kimi/lunar-plus", "responses"),
    ("kimi/lunar", "chat_completions"),
    ("glm/heavy-next", "responses"),
    ("glm/heavy", "responses"),
    ("openrouter/openai/stepwise", "responses"),
])
def test_transport_defaults_and_explicit_model_reply_apis(model, api):
    paths.models_file().write_text(
        '[openai.models.special-search-api]\nreply_api = "chat_completions"\n'
        '[kimi.models.lunar]\nreply_api = "chat_completions"\n',
    )
    assert selected(model).api.NAME == api


def test_custom_url_does_not_inherit_capabilities_search_or_key(monkeypatch, discovered):
    model = "openai/prism"
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-official")
    discovered("openai")
    assert features.effort_support(model, selected(model), "off", tools=True) is False
    paths.models_file().write_text(
        '[openai]\nurl = "http://local.invalid/v1"\ncontext_window = 32768\n',
    )
    route = selected(model)
    assert route.api is responses
    assert route.url == route.reply_url == "http://local.invalid/v1"
    assert features.effort_support(model, route, "off", tools=True) is None
    assert features.request_effort(model, route, "high", tools=True) == "high"
    assert "search_api" not in servers.table()["openai"]
    assert servers.environment_key(route) is None
    assert "OPENAI_API_KEY" in servers.key_envs()
    with paths.models_file().open("a") as file:
        file.write('api = "chat_completions"\n')
    assert selected(model).api is chat_completions
    assert selected(model).reply_url == "http://local.invalid/v1"


@pytest.mark.parametrize("version,api", [
    ("0.12.7", chat_completions), ("0.13.2", chat_completions),
    ("0.13.3", responses), ("0.40.12", responses), ("unknown", responses),
    (None, responses),
])
def test_ollama_routes_by_its_local_release(monkeypatch, version, api):
    import httpx2

    url = servers.catalog()["ollama"]["url"]
    seen = []

    def metadata(request):
        seen.append((request.method, str(request.url)))
        assert "Authorization" not in request.headers
        status = 404 if version is None else 200
        return httpx2.Response(status, json={"version": version}, request=request)

    def get(url, *, timeout, trust_env):
        assert timeout <= 1 and not trust_env
        with httpx2.Client(transport=httpx2.MockTransport(metadata)) as client:
            return client.get(url)

    monkeypatch.setattr(directory, "_server_versions", {})
    monkeypatch.setattr(directory, "read_server_version", READ_SERVER_VERSION)
    monkeypatch.setattr(httpx2, "get", get)
    paths.models_file().write_text('[ollama]\ncontext_window = 32768\n')
    assert selected("local-test:latest").api is api
    assert selected("local-test:latest").api is api
    assert seen == [("GET", url.removesuffix("/v1") + "/api/version")]


def test_an_api_pin_and_url_override_skip_ollama_metadata(monkeypatch):
    def unexpected(_):
        pytest.fail("This route must not ask for an Ollama version.")

    monkeypatch.setattr(directory, "server_version", unexpected)
    paths.models_file().write_text('[ollama]\napi = "chat_completions"\n')
    assert selected("example").api is chat_completions
    paths.models_file().write_text('[ollama]\nurl = "http://local.invalid/v1"\n')
    assert selected("example").api is responses


def test_glm_changes_reply_base_only_on_its_documented_route():
    paths.models_file().write_text('[glm.models.heavy-next]\nresponses_reasoning_efforts = ["high"]\n')
    model = "glm/heavy-next"
    route = selected(model)
    assert route.url == "https://open.bigmodel.cn/api/paas/v4"
    assert route.reply_url == "https://open.bigmodel.cn/api/v1"
    assert features.request_effort(model, route, "high", tools=True) == "high"
    assert features.effort_support(model, route, "low", tools=True) is False
    paths.models_file().write_text('[glm]\napi = "chat_completions"\n')
    chat = selected(model)
    assert chat.reply_url == route.url
    assert features.request_effort(model, chat, "low", tools=True) == "low"
    paths.models_file().write_text(
        '[glm]\nurl = "http://local.invalid/custom"\n',
    )
    assert selected(model).reply_url == "http://local.invalid/custom"


def test_explicit_chat_distinguishes_tool_and_tool_free_requests():
    paths.models_file().write_text(
        '[openai]\napi = "chat_completions"\n[openai.models.prism]\nchat_tool_efforts = []\n'
        '[openai.models.prism-small]\nchat_reasoning_efforts = ["none", "high"]\nchat_tool_efforts = ["default", "none"]\n',
    )
    sol = "openai/prism"
    assert features.request_effort(sol, selected(sol), "high") == "high"
    with pytest.raises(UnsupportedModelRequest, match="cannot use ZERO"):
        features.request_effort(sol, selected(sol), "high", tools=True)
    mini = "openai/prism-small"
    assert features.request_effort(mini, selected(mini), "none", tools=True) == "none"
    with pytest.raises(UnsupportedModelRequest, match="Choose Default, none"):
        features.request_effort(mini, selected(mini), "high", tools=True)


def test_documented_binary_off_and_availability():
    paths.models_file().write_text(
        '[kimi.models.lunar]\nreply_api = "chat_completions"\nchat_reasoning_efforts = []\n'
        'chat_thinking_field = "thinking"\nthinking_toggle = true\n',
    )
    model = "kimi/lunar"
    route = selected(model)
    effort = features.request_effort(model, route, "off", tools=True)
    request = chat_completions.request(
        "lunar", [], effort=effort, thinking_field=route.chat_thinking_field,
    )
    assert request["thinking"] == {"type": "disabled"}
    assert "reasoning_effort" not in request
    with pytest.raises(UnsupportedModelRequest, match="thinking effort high"):
        features.request_effort(model, route, "high", tools=True)


@pytest.mark.parametrize("report", [
    {"reasoning": {"supported_efforts": ["xhigh", "medium"]}},
    {"supported_reasoning_levels": ["xhigh", "medium"]},
    {"supported_reasoning_levels": [
        {"effort": "xhigh", "description": "Extensive reasoning"},
        {"effort": "medium", "description": "Moderate reasoning"},
    ]},
], ids=["openrouter", "strings", "objects"])
def test_live_effort_lists_are_connection_scoped_and_win_over_catalog(monkeypatch, report):
    url = "https://openrouter.ai/api/v1"
    model = "router/example"
    route = {"url": url, "context_window": 8192, "reasoning_efforts": ["low"],
             "reports_reasoning_efforts": True}
    catalog = servers.catalog()
    monkeypatch.setitem(servers.CACHE, "shipped", {
        **catalog, "openrouter": {**catalog["openrouter"], **route},
        "alternate": route,
    })
    monkeypatch.setenv("OPENROUTER_API_KEY", "first-fixture")
    results = [
        [{"id": model, **report}],
        [{"id": model, "supported_reasoning_levels": []}, {"id": "second-only"}],
        [{"id": model, "reasoning": {"supported_efforts": None}}],
        [{"id": model, "reasoning": {"supported_efforts": ["", "high"]}}],
    ]
    seen = []

    def rows(address, key, api, *, documents):
        seen.append((address, key))
        return results[len(seen) - 1]

    monkeypatch.setattr(directory, "rows", rows)
    service = ModelService()
    paid = {"model": f"openrouter/{model}", "tools": True}
    alternate = {"model": f"alternate/{model}", "cached_only": True}
    measured = service.features_message(paid)["thinking_effort"]
    assert measured["values"] == ["xhigh", "medium"] and measured["source"] == "server"
    assert features.request_effort(paid["model"], selected(paid["model"]), "xhigh") == "xhigh"
    roster = directory.listing(url, servers.NO_KEY, server="alternate")
    assert [row["id"] for row in roster] == [model, "second-only"]
    empty = service.features_message(alternate)["thinking_effort"]
    assert empty["values"] == [] and empty["status"] == "verified_none"
    assert service.features_message({**paid, "cached_only": True})["thinking_effort"] == measured
    directory._saved_reports.pop(directory.windows_file())
    assert service.features_message(alternate)["thinking_effort"] == empty
    assert service.features_message({**paid, "cached_only": True})["thinking_effort"] == measured

    for key in ("rotated-fixture", "another-fixture"):
        monkeypatch.setenv("OPENROUTER_API_KEY", key)
        fallback = service.features_message(paid)["thinking_effort"]
        assert fallback["values"] == ["low"] and fallback["source"] == "catalog"
    assert seen == [(url, key) for key in (
        "first-fixture", servers.NO_KEY, "rotated-fixture", "another-fixture",
    )]


@pytest.mark.parametrize("invalid", [{}, {"effort": ""}, {"effort": "model_default"}, 1])
def test_malformed_reported_level_does_not_certify_a_partial_list(invalid):
    reported = {"supported_reasoning_levels": [{"effort": "high"}, invalid]}
    assert directory.listed_efforts(reported) is None


def test_native_max_round_trips_as_a_literal(discovered, monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "offline-fixture")
    from dev.evalkit.scripted import ScriptedModel

    model_name = "deepseek/swift"
    recorded = ScriptedModel([{"content": "OK."}])
    model = servers.Model(model_name, recorded, timeout=4, effort="max")
    question = (entries.root("text", "user", text="Say OK."),)
    assert model.call(question, []).content == "OK."
    assert recorded.options[0]["reasoning"] == {"effort": "max"}
    assert "max" in features.effort_capability(model_name, model.server)["values"]


def test_mixed_chat_route_keeps_toggle_and_literal_max_separate():
    paths.models_file().write_text('[glm]\napi = "chat_completions"\n')
    with paths.models_file().open("a") as file:
        file.write('[glm.models.heavy]\nchat_reasoning_efforts = ["high", "max"]\nthinking_toggle = true\n')
    model = "glm/heavy"
    route = selected(model)
    capability = features.effort_capability(model, route, tools=True)
    assert capability["thinking_toggle"] and capability["values"] == ["high", "max"]
    body = chat_completions.request("heavy", [], effort="max", **route.request_options())
    assert body["reasoning_effort"] == "max" and "thinking" not in body
    body = chat_completions.request("heavy", [], effort="off", **route.request_options())
    assert body["thinking"] == {"type": "disabled"} and "reasoning_effort" not in body


def test_default_effort_omits_the_request_field_without_effort_discovery(monkeypatch):
    model = "openai/prism-pro"
    server = selected(model)

    def unexpected(*args, **kwargs):
        pytest.fail("an omitted effort looked up effort metadata")

    monkeypatch.setattr(directory, "listing", unexpected)
    monkeypatch.setattr(features, "measure", unexpected)
    assert features.request_effort(model, server, "default", tools=True) is None
    assert "reasoning" not in responses.request("prism-pro", [], effort="default")


@pytest.mark.parametrize("model", ["openai/prism-flex", "openai_chatgpt/prism-flex"])
@pytest.mark.parametrize("choice,wire", [(None, "disabled"), ("default", "disabled"), ("max", "max")])
def test_default_unclamped_reasoning_keeps_summaries(model, choice, wire):
    from first_party import codex_page
    from components.model.providers.openai import account_rows

    route = selected(model)
    connection = directory.connection_key(route.url, route.name, "synthetic")
    directory.listing(route.url, "synthetic", server=route.name,
                      fetch=lambda _: account_rows(codex_page()))
    assert route.reported_efforts(connection) == ["disabled", "low", "medium", "high", "xhigh", "max"]
    effort = features.request_effort(model, route, choice, tools=True, connection=connection)
    body = responses.request("prism-flex", [], effort=effort, **route.request_options())
    assert body["reasoning"] == {"effort": wire, "summary": "auto"}


@pytest.mark.parametrize("model", [
    "openai/prism-pro", "openai/stepwise", "google/aurora", "deepseek/swift",
])
def test_other_routes_keep_their_native_default(model):
    route = selected(model)
    effort = features.request_effort(model, route, None, tools=True, connection=None)
    assert effort is None
    body = route.api.request(model.split("/")[1], [], effort=effort, **route.request_options())
    assert "reasoning" not in body and "reasoning_effort" not in body
    assert "thinking_level" not in str(body)
    if model == "openai/prism-pro":
        assert features.request_effort(model, route, "max", tools=True, connection=None) == "max"


def test_native_items_cannot_restore_a_replaced_call():
    call = {"id": "call_1", "function": {"name": "read_file", "arguments": "{}"}}
    reasoning = {"type": "reasoning", "encrypted_content": "opaque"}
    native = {"type": "function_call", "call_id": "call_1", "id": "fc_1",
              "name": "read_file", "arguments": "{}"}
    message = {"role": "assistant", "tool_calls": [call], "provider_state": {
        "route": "origin", "items": [reasoning, native],
    }}
    def projected(message, route):
        entry = assistant_entry(message)
        calls = tuple(entries.matching(entry, "tool_call"))
        return list(responses.assistant_items(entry, route, True, calls,
                                             entries.project(entry)))

    assert projected(message, "origin") == [reasoning, {
        key: value for key, value in native.items() if key != "id"
    }]
    changed = {
        **message,
        "tool_calls": [{**call, "function": {"name": "other", "arguments": "{}"}}],
    }
    for items in (projected(message, "other"), projected(changed, "origin"),
                  projected({**message, "tool_calls": []}, "origin")):
        assert all("encrypted_content" not in item and "id" not in item
                   for item in items)
    assert native in message["provider_state"]["items"]


def test_changed_public_text_stays_changed():
    article = {"role": "assistant", "content": "redacted",
               "provider_state": {"route": "origin", "items": [{
                   "type": "reasoning", "encrypted_content": "private-thought",
               }, {
                   "type": "message", "content": [{
                       "type": "output_text", "text": "original",
                   }],
               }]}}
    entry = assistant_entry(article)
    _, [thought, message] = responses.items((entry,), route="origin")
    assert thought["encrypted_content"] == "private-thought"
    assert message["content"] == article["content"]
