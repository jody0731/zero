"""The servers ZERO knows: its catalog (model/catalog.toml), the user's
servers and changes in models.toml, a window per server or model, and each
server's key (model/servers.py). No test reaches a real API: a server of
one's own is a fake one on localhost (fake_server.py)."""

import json
import tomllib

import pytest
from credential_fixtures import seed_model_key
from fake_server import FakeServer
from helpers import run_bash

import assembly
from components import model
import components.model.servers as servers
import paths
import components.sandbox.sandbox as sandbox
from core import entries
from core.llm import complete
from components.model.apis import APIS, DEFAULT, responses


def models_toml(text):
    """The user's models.toml, as written."""
    paths.models_file().write_text(text)


@pytest.fixture
def no_keys(tmp_path, monkeypatch):
    """No keys in the environment, and an empty keys file."""
    for name in servers.key_envs():
        monkeypatch.delenv(name, raising=False)


# ------------------------------------------------------------- the catalog


def test_the_catalog_is_whole():
    shipped = tomllib.loads(servers.CATALOG.read_text())
    assert {"deepseek", "ollama"} <= set(shipped)
    for name, entry in shipped.items():
        assert entry["title"] and entry["url"].startswith(("http://", "https://"))
        assert entry.get("api", DEFAULT) in APIS
        assert entry.get("reply_api", DEFAULT) in APIS
        assert set(entry) <= set(servers.SERVER_FIELDS), name
        forbidden = {"models", "price", "context_window", "context_stop", "capabilities", "suggested_models"}
        assert not forbidden.intersection(entry)
        assert not any(field.endswith("_model") for field in entry)
    # Ollama's window is the server's own setting, so the user's to give
    assert "context_window" not in shipped["ollama"]
    assert not shipped["ollama"].get("models")


def test_zeros_code_has_no_default_model():
    assert not hasattr(model, "DEFAULT_MODEL")
    row = next(s for s in model.SETTINGS if s.name == "model")
    assert row.default is None and "ZERO" not in row.unset_means


def test_deepseek_resolves_with_its_exact_reported_limits(discovered):
    server, served_name = servers.resolve("deepseek/swift")
    assert (server.name, served_name) == ("deepseek", "swift")
    assert server.url == "https://api.deepseek.com"
    assert server.context_window == 1_048_576
    assert server.max_output_tokens == 393_216
    assert server.price is None
    assert server.api is responses
    assert server.key_env == "DEEPSEEK_API_KEY"


def test_a_server_says_whether_it_refuses_an_overlong_request(discovered):
    # Tried on DeepSeek (12 Nov): a request of 1.78M tokens came back 400,
    # "This model's maximum context length is 1048576 tokens"; OpenAI's docs
    # give context_length_exceeded. A server not known to refuse may cut one
    # silently (Ollama), so none is assumed to
    assert servers.resolve("deepseek/swift")[0].refuses_overlong_requests
    assert servers.resolve("openai/prism-small")[0].refuses_overlong_requests
    models_toml('[ollama]\ncontext_window = 32768\n'
                '[mine]\nurl = "http://localhost:9/v1"\ncontext_window = 8192\n'
                'refuses_overlong_requests = true\n')
    assert not servers.resolve("ornith-1.5:9b")[0].refuses_overlong_requests
    assert servers.resolve("mine/m")[0].refuses_overlong_requests
    models_toml('[mine]\nurl = "http://localhost:9/v1"\ncontext_window = 8192\n'
                'refuses_overlong_requests = "yes"\n')
    with pytest.raises(servers.ModelServerError, match="wrong type"):
        servers.resolve("mine/m")


def test_a_bare_name_goes_to_ollama_with_the_window_the_user_gave():
    models_toml("[ollama]\ncontext_window = 32768\n")
    server, served_name = servers.resolve("ornith-1.5:9b")
    assert (server.name, served_name) == ("ollama", "ornith-1.5:9b")
    assert server.url == "http://localhost:11434/v1"
    assert server.context_window == 32768
    assert server.key_env is None and server.api is responses


def test_a_model_with_no_window_stops_and_says_where_to_give_one():
    paths.models_file().unlink()
    with pytest.raises(servers.ModelServerError) as stopped:
        servers.resolve("orchid:9b")
    assert "context_window" in str(stopped.value)
    assert str(paths.models_file()) in str(stopped.value)


# ------------------------------------------------- the user's models.toml


def test_a_server_of_ones_own_is_reached_by_its_name():
    models_toml('[myserver]\nurl = "http://localhost:8080/v1"\n'
                'context_window = 65536\n')
    server, served_name = servers.resolve("myserver/some-model")
    assert (server.name, served_name) == ("myserver", "some-model")
    assert server.title == "myserver"
    assert server.url == "http://localhost:8080/v1"
    assert server.context_window == 65536
    assert server.api is responses and server.price is None
    # Without a key named, none is needed
    assert server.key_env is None


def test_a_models_own_lines_beat_its_servers():
    models_toml('[myserver]\nurl = "http://localhost:8080/v1"\ncontext_window = 65536\n'
            '[myserver.models]\n"long" = { context_window = 131072, '
            "context_stop = 90000 }\n")
    assert servers.resolve("myserver/long")[0].context_window == 131072
    assert servers.resolve("myserver/other")[0].context_window == 65536


def test_a_models_toml_from_before_0_6_2_8_reads_under_the_names_now():
    # `name` was the title, `context` the context window; the file stays as
    # it is, and a line under its new name beats its old one
    text = ('[myserver]\nname = "Mine"\nurl = "http://localhost:8080/v1"\n'
            'context = 65536\n[myserver.models]\n"long" = { context = 131072 }\n'
            '[box]\nurl = "http://localhost:8081/v1"\ncontext = 1\n'
            'context_window = 4096\n')
    models_toml(text)
    server = servers.resolve("myserver/some-model")[0]
    assert (server.title, server.context_window) == ("Mine", 65536)
    assert servers.resolve("myserver/long")[0].context_window == 131072
    assert servers.resolve("box/m")[0].context_window == 4096
    assert paths.models_file().read_text() == text


def test_a_line_in_models_toml_edits_a_shipped_server_and_the_rest_stays(discovered):
    models_toml('[deepseek]\nurl = "https://proxy.example/v1"\n'
            'context_window = 65536\n'
            '[ollama]\nurl = "http://localhost:11500/v1"\ncontext_window = 8192\n')
    deepseek, _ = servers.resolve("deepseek/swift")
    assert deepseek.url == "https://proxy.example/v1"
    assert deepseek.key_env is None and deepseek.api is responses
    assert deepseek.price is None
    ollama, _ = servers.resolve("ornith-1.5:9b")
    assert (ollama.url, ollama.context_window) == ("http://localhost:11500/v1", 8192)


def test_a_name_without_a_known_prefix_stays_with_ollama():
    models_toml("[ollama]\ncontext_window = 32768\n")
    server, served_name = servers.resolve("hf.co/someone/model:q4")
    assert (server.name, served_name) == ("ollama", "hf.co/someone/model:q4")


@pytest.mark.parametrize("text, said", [
    ("[myserver\n", "can't read"),
    ('[myserver]\ncontext_window = 4096\n', "url"),
    ('[myserver]\nurl = "http://x/v1"\ncontext_window = "big"\n', "context_window"),
    ('[myserver]\nurl = "http://x/v1"\napi = "soap"\n', "api is one of"),
])
def test_a_broken_models_toml_stops_and_says_what_is_wrong(text, said):
    models_toml(text)
    with pytest.raises(servers.ModelServerError, match=said) as stopped:
        servers.resolve("myserver/m")
    assert str(paths.models_file()) in str(stopped.value)


# What this ZERO doesn't know of the file, an older release's lines or a
# newer one's, is left out and said; the rest is read
@pytest.mark.parametrize("text, said", [
    ('[myserver]\nurl = "http://x/v1"\ncolour = 1\n', "colour"),
    ('[myserver]\nurl = "http://x/v1"\nthinking = true\n', "measured now"),
    ('[myserver]\nurl = "http://x/v1"\n[myserver.models]\n"m" = { size = 1 }\n',
     "size"),
    ('model = "x"\n[myserver]\nurl = "http://x/v1"\n', "model"),
])
def test_what_models_toml_says_beyond_this_zero_is_left_out_and_said(text, said):
    models_toml(text.replace('url = "http://x/v1"\n',
                             'url = "http://x/v1"\ncontext_window = 4096\n', 1))
    assert servers.resolve("myserver/m")[0].url == "http://x/v1"
    assert any(said in note for note in servers.notes())


def test_models_toml_is_read_again_when_it_changes():
    models_toml('[myserver]\nurl = "http://localhost:8080/v1"\ncontext_window = 4096\n')
    assert servers.resolve("myserver/m")[0].context_window == 4096
    models_toml('[myserver]\nurl = "http://localhost:8080/v1"\ncontext_window = 8192\n')
    assert servers.resolve("myserver/m")[0].context_window == 8192


# ------------------------------------------------------------------ keys


def test_a_keyless_server_can_use_a_saved_credential(
    no_keys,
):
    models_toml('[myserver]\nurl = "http://localhost:8080/v1"\ncontext_window = 4096\n')
    server, _ = servers.resolve("myserver/m")
    assert servers.api_key(server) == servers.NO_KEY
    seed_model_key("myserver", "from-file", server.url)
    assert servers.api_key(server) == "from-file"


def test_a_named_key_variable_comes_first_then_the_file_then_it_stops(
    no_keys, monkeypatch,
):
    models_toml('[myserver]\nurl = "http://localhost:8080/v1"\ncontext_window = 4096\n'
            'key_env = "MYSERVER_API_KEY"\n')
    server, _ = servers.resolve("myserver/m")
    with pytest.raises(servers.ModelServerError, match="MYSERVER_API_KEY"):
        servers.api_key(server)
    seed_model_key("myserver", "from-file", server.url)
    assert servers.api_key(server) == "from-file"
    monkeypatch.setenv("MYSERVER_API_KEY", "from-env")
    assert servers.api_key(server) == "from-env"


def test_every_declared_key_variable_is_known_for_stripping():
    models_toml('[myserver]\nurl = "http://localhost:8080/v1"\ncontext_window = 4096\n'
            'key_env = "MYSERVER_API_KEY"\n')
    names = servers.key_envs()
    assert {"DEEPSEEK_API_KEY", "MYSERVER_API_KEY"} <= set(names)


def test_commands_never_see_a_declared_servers_key(tmp_path, monkeypatch):
    models_toml('[myserver]\nurl = "http://localhost:8080/v1"\ncontext_window = 4096\n'
            'key_env = "MYSERVER_API_KEY"\n')
    monkeypatch.setenv("MYSERVER_API_KEY", "sk-mine-secret")
    monkeypatch.setenv("AGENT_TEST_VISIBLE", "still-here")
    show = "env | grep -E 'MYSERVER|AGENT_TEST'"
    for box in (sandbox.Sandbox(tmp_path / "ws"), sandbox.Unsandboxed(tmp_path)):
        output = run_bash(show, sandbox=box).text
        assert "sk-mine-secret" not in output
        # Control: the rest of the environment is passed on
        assert "still-here" in output


def test_an_unreadable_models_toml_stops_commands_rather_than_risk_a_key(
    tmp_path,
):
    models_toml("[myserver\n")
    with pytest.raises(sandbox.SandboxError, match="models.toml"):
        sandbox.harness_free_env()
    # Fail closed: the command doesn't run, with or without the sandbox
    for box in (sandbox.Sandbox(tmp_path / "ws"), sandbox.Unsandboxed(tmp_path)):
        with pytest.raises(sandbox.SandboxError):
            run_bash(f"touch {tmp_path}/ran", sandbox=box)
    assert not (tmp_path / "ran").exists()


# ------------------------------------------------ a server of one's own


@pytest.mark.parametrize("name,served,api_setting,path", [
    ("myserver", "small", "", "/v1/responses"),
    ("myserver", "small", 'api = ""\n', "/v1/responses"),
    ("myserver", "small", 'api = "chat_completions"\n', "/v1/chat/completions"),
    ("kimi", "lunar", 'models.lunar.reply_api = "chat_completions"\n', "/v1/chat/completions"),
])
def test_first_ordinary_reply_on_the_selected_route(
        tmp_path, no_keys, monkeypatch, name, served, api_setting, path):
    def require_route(handler, body):
        if handler.path == path and body.get("tools"):
            return False
        handler.answer(400, {"error": {"message": "Expected reply API and tools"}})
        return True

    key = "synthetic-kimi" if name == "kimi" else servers.NO_KEY
    with FakeServer(reply="hi from my server", unlisted=True, key=key,
                    answer_model=require_route) as server:
        if name == "kimi":
            catalog = servers.catalog()
            monkeypatch.setitem(servers.CACHE, "shipped", {
                **catalog, name: {**catalog[name], "url": server.url},
            })
            monkeypatch.setenv("MOONSHOT_API_KEY", key)
        models_toml(
            f'[{name}]\nurl = "{server.url}"\ncontext_window = 32768\n{api_setting}',
        )
        session = assembly.make_session(
            f"{name}/{served}", tmp_path, mode="workspace", ask=None,
            instructions=None, workspace=tmp_path / "ws",
        )
        session.run_turn("Say hi.")
    [(requested, auth, body)] = [
        entry for entry in server.seen
        if entry[0] in ("/v1/responses", "/v1/chat/completions")
    ]
    assert requested == path and body["model"] == served
    assert auth == f"Bearer {key}"
    if path == "/v1/responses":
        assert body["store"] is False and "reasoning" not in body
        assert any(tool["name"] == "read_file" for tool in body["tools"])
    else:
        assert "reasoning_effort" not in body
        assert any(tool["function"]["name"] == "read_file" for tool in body["tools"])
    assert session.settings["server"] == name
    assert session.settings["context_limit"] == 32768
    assert entries.project(session.entries[-1]) == "hi from my server"


def test_a_servers_saved_key_reaches_it(tmp_path, no_keys):
    with FakeServer(key="sk-mine") as server:
        models_toml(f'[myserver]\nurl = "{server.url}"\ncontext_window = 4096\n')
        seed_model_key("myserver", "sk-mine", server.url)
        client = servers.make_client("myserver/small", timeout=5)
        reply = complete(responses, client, "small",
                         (entries.root("text", "user", text="q"),), silence=5)
    assert server.seen[-1][1] == "Bearer sk-mine"
    assert reply.content.strip() == "hello from the server"


def test_users_price_beats_a_directory_and_a_model_unknown_has_none():
    models_toml('[deepseek]\ncontext_window = 65536\n'
                '[deepseek.models]\n"swift-pro" = { price = [1, 2, 3] }\n'
                '[myserver]\nurl = "http://localhost:8080/v1"\n'
                'context_window = 65536\n')
    server, _ = servers.resolve("deepseek/swift-pro")
    assert server.price == (1, 2, 3)
    # A model the fill doesn't know, and a server of one's own: no price
    server, _ = servers.resolve("deepseek/swift-latest")
    assert server.price is None
    server, _ = servers.resolve("myserver/swift-pro")
    assert server.price is None
