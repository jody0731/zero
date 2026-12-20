"""Connecting a model (model/connect.py, through model/service.py's messages):
`model/server/list` lists every server and whether its key is there,
`…/probe` asks a server for its models, `…/connect` makes a one-token test
call and saves the server, its key and the default, `…/disconnect` takes them
back. Each message is whole in one request: the server keeps nothing between a
screen's steps. Servers are fake ones on localhost (fake_server.py)."""

import json
import stat
import tomllib

import pytest
from credential_fixtures import saved_model_key, seed_model_key
from fake_server import FakeServer

import components.model.servers as servers
import custody
import paths
import settings
from server.main import build_runtime
from server.server import Server
from components.model.service import ModelService
from protocol import messages


@pytest.fixture
def no_keys(monkeypatch):
    for name in servers.key_envs():
        monkeypatch.delenv(name, raising=False)
    paths.models_file().unlink(missing_ok=True)
    paths.config_file().unlink(missing_ok=True)


@pytest.fixture
def service(no_keys):
    """The service as a server holds it, on the home's config.toml."""
    return ModelService(config=settings.Config())


def toml(path):
    return tomllib.loads(path.read_text()) if path.exists() else {}


def the_default():
    return settings.Config()()["model"]


def replies(server):
    return [body for path, _, body in server.seen
            if path in ("/v1/responses", "/v1/chat/completions")]


# ---------------------------------------------------------- the messages


def test_model_server_message_declarations():
    for verb in ("list", "probe", "connect", "disconnect"):
        assert f"model/server/{verb}" in messages.MESSAGES


def test_a_server_serves_the_four_messages(paths, no_keys):
    zero = Server(build_runtime(paths, model="scripted"), paths)
    reply = zero.answer({"message": "model/server/list"})
    assert reply["ok"]
    assert zero.answer({"message": "model/server/disconnect",
                        "name": "nothing-here"})["ok"]


# ------------------------------------------------------------- servers


def test_servers_lists_the_catalog_and_whether_each_key_is_there(service):
    reply = service.servers_message({})
    assert reply["ok"]
    rows = {row["name"]: row for row in reply["servers"]}
    assert rows["deepseek"]["key_state"] == "missing"
    assert rows["deepseek"]["title"] == "DeepSeek"
    assert rows["ollama"]["key_state"] == "none needed"
    assert not rows["deepseek"]["user_added"]
    seed_model_key("deepseek", "sk-there")
    rows = {row["name"]: row for row in service.servers_message({})["servers"]}
    assert rows["deepseek"]["key_state"] == "there"
    # Whether, never what
    assert "sk-there" not in repr(rows)


def test_a_fresh_home_is_not_ready_and_says_why(service):
    reply = service.servers_message({})
    assert reply["default"] is None
    assert "no model" in reply["not_ready_reason"]


def test_a_default_without_its_key_is_not_ready(service):
    from first_party import discover
    paths.config_file().write_text('model = "deepseek/swift"\n')
    assert "no API key for deepseek" in service.servers_message({})["not_ready_reason"]
    seed_model_key("deepseek", "sk-there")
    discover("deepseek")
    # Ready is checked here, with no call: a wrong key shows at the first turn
    assert service.servers_message({})["not_ready_reason"] is None


@pytest.mark.parametrize("name,model", [
    ("openai", "prism"), ("deepseek", "swift"),
])
def test_a_legacy_key_file_is_ignored_at_runtime(service, name, model):
    paths.models_file().write_text(f'[{name}]\ncontext_window = 32768\n')
    old = f'[{name}]\napi_key = "synthetic-from-previous-install"\n'
    legacy = paths.home() / "keys.toml"
    legacy.write_text(old)
    route, _ = servers.resolve(f"{name}/{model}", refresh=False)
    with pytest.raises(servers.ModelServerError, match="no API key"):
        servers.api_key(route)
    assert legacy.read_text() == old


def test_a_default_without_a_window_is_not_ready(discovered, service):
    paths.config_file().write_text('model = "orchid:9b"\n')
    assert "no context window" in service.servers_message({})["not_ready_reason"]


def test_a_broken_models_toml_is_said(service):
    paths.models_file().write_text("[mine\n")
    reply = service.servers_message({})
    assert not reply["ok"] and "models.toml" in reply["error"]


# ------------------------------------------------------------- probe


def test_probe_lists_a_servers_models_with_the_windows_it_reports(service):
    with FakeServer(models=["small", "big"], windows={"big": 65536}) as server:
        reply = service.probe_message({"url": server.url})
    assert reply["ok"]
    assert reply["models"] == [{"id": "small", "context_window": None},
                               {"id": "big", "context_window": 65536}]
    assert reply["url"] == server.url


def test_probe_finds_the_v1_a_local_url_left_out(service):
    with FakeServer() as server:
        bare = server.url.removesuffix("/v1")
        reply = service.probe_message({"url": bare})
    assert reply["ok"] and reply["url"] == server.url


def test_a_wrong_key_is_said_and_never_echoed(service):
    with FakeServer(key="sk-right") as server:
        reply = service.probe_message({"url": server.url, "key": "sk-wrong-123"})
    assert not reply["ok"]
    assert "401" in reply["error"] or "key" in reply["error"].lower()
    assert "sk-wrong-123" not in reply["error"]


def test_a_stored_key_goes_only_to_its_own_servers_url(service):
    seed_model_key("deepseek", "sk-stored")
    with FakeServer() as elsewhere:
        service.probe_message({"name": "deepseek", "url": elsewhere.url})
    # A URL typed for a server takes a typed key, or none
    assert elsewhere.seen and all(auth is None for _, auth, _ in elsewhere.seen)


def test_probe_by_name_takes_the_servers_url_and_stored_key(service):
    with FakeServer(key="sk-stored") as server:
        paths.models_file().write_text(f'[mine]\nurl = "{server.url}"\n'
                                       'context_window = 4096\n')
        seed_model_key("mine", "sk-stored", server.url)
        reply = service.probe_message({"name": "mine"})
    assert reply["ok"] and server.seen[-1][1] == "Bearer sk-stored"


def test_a_changed_custom_url_requires_its_own_key(service):
    from components.model import connect

    old = "https://old.example/v1"
    with FakeServer(key="sk-new") as target:
        paths.models_file().write_text(
            f'[mine]\nurl = "{target.url}"\ncontext_window = 8192\n',
        )
        seed_model_key("mine", "sk-old", old)
        config = service.servers_message({})
        row = next(r for r in config["servers"] if r["name"] == "mine")
        assert row["key_state"] == "missing" and row["has_saved_key"]
        reply = service.probe_message({"name": "mine"})
        assert not reply["ok"] and "current URL" in reply["error"]
        assert not target.seen
        assert saved_model_key("mine") == "sk-old"
        connect.set_key("mine", "sk-new")
        assert service.probe_message({"name": "mine"})["ok"]
        assert target.seen == [("/v1/models", "Bearer sk-new", None)]


def test_connecting_to_a_new_url_drops_the_old_routes_settings(service, monkeypatch):
    monkeypatch.setenv("MINE_API_KEY", "sk-old")
    paths.models_file().write_text(
        '[mine]\nurl = "https://old.example/v1"\n'
        'key_env = "MINE_API_KEY"\nresponses_url = "https://old.example/special"\n'
        'reasoning_efforts = ["low"]\n',
    )
    with FakeServer() as target:
        reply = service.connect_message({
            "name": "mine", "url": target.url, "model": "small",
            "context_window": 8192, "key": "",
        })
        assert reply["ok"], reply
        assert target.seen[-1][0:2] == ("/v1/responses", "Bearer none")
        route, _ = servers.resolve("mine/small")
        assert route.reply_url == target.url
        assert route.reasoning_efforts is None and route.key_env is None


# ------------------------------------------------------------- connect


def test_a_server_of_ones_own_is_tested_then_saved_and_becomes_the_default(
        service):
    with FakeServer(models=["small"]) as server:
        reply = service.connect_message({
            "name": "mine", "url": server.url, "key": "", "model": "small",
            "context_window": 8192, "title": "My server",
        })
        sent = replies(server)
    assert reply["ok"], reply
    assert reply["model"] == "mine/small" and reply["default"]
    assert len(sent) == 1 and sent[0]["max_output_tokens"] == 16
    assert server.seen[-1][0] == "/v1/responses"
    assert sent[0]["model"] == "small"
    assert toml(paths.models_file())["mine"] == {
        "title": "My server", "url": server.url,
        "context_windows": {server.url: {"small": 8192}},
    }
    # No key given, none kept
    assert saved_model_key("mine") is None
    assert the_default() == "mine/small"
    server, api = servers.resolve("mine/small")
    assert server.context_window == 8192 and api == "small"


def test_a_catalog_servers_key_is_saved_owner_only_and_nothing_else(service):
    with FakeServer(key="sk-new", models=["swift"],
                    windows={"swift": 65_536}) as server:
        # The catalog's URL is DeepSeek's: a line written here points it at
        # the fake (a line in models.toml wins)
        paths.models_file().write_text(
            "# my servers\n"
            f'[deepseek]\nurl = "{server.url}"\n'
        )
        reply = service.connect_message({"name": "deepseek", "key": "sk-new",
                                   "model": "swift"})
    assert reply["ok"], reply
    assert reply["model"] == "deepseek/swift"
    keys = paths.auth_local_file()
    assert saved_model_key("deepseek") == "sk-new"
    assert stat.S_IMODE(keys.stat().st_mode) == 0o600
    # The endpoint reported its window. No user setting was added.
    assert toml(paths.models_file())["deepseek"] == {"url": server.url}
    assert paths.models_file().read_text().startswith("# my servers\n")
    assert "sk-new" not in repr(reply)


def test_the_key_is_written_only_to_the_secret_file(service):
    with FakeServer(key="sk-secret-42") as server:
        service.connect_message({"name": "mine", "url": server.url,
                           "key": "sk-secret-42", "model": "small",
                           "context_window": 4096})
    home = paths.home()
    holders = [p for p in home.rglob("*") if p.is_file()
               and b"sk-secret-42" in p.read_bytes()]
    assert holders == [paths.auth_local_file()]


def test_a_new_key_replaces_the_old_and_keeps_the_other_tables(service):
    seed_model_key("other", "sk-other", "https://other.example/v1")
    seed_model_key("mine", "sk-old", "https://old.example/v1")
    with FakeServer(key="sk-fresh") as server:
        reply = service.connect_message({"name": "mine", "url": server.url,
                                   "key": "sk-fresh", "model": "small",
                                   "context_window": 4096})
    assert reply["ok"], reply
    assert saved_model_key("other") == "sk-other"
    assert saved_model_key("mine") == "sk-fresh"
    assert servers.read_keys()["mine"]["url"] == server.url


def test_the_window_comes_from_the_server_when_it_says(service):
    with FakeServer(models=["big"], windows={"big": 65536}) as server:
        reply = service.connect_message({"name": "mine", "url": server.url,
                                   "model": "big"})
    assert reply["ok"], reply
    assert servers.resolve("mine/big")[0].context_window == 65536
    assert toml(paths.models_file())["mine"] == {"title": "mine", "url": server.url}


def test_no_window_anywhere_is_refused_before_any_call(service):
    with FakeServer() as server:
        reply = service.connect_message({"name": "mine", "url": server.url,
                                   "model": "small"})
        sent = replies(server)
    assert not reply["ok"] and "window" in reply["error"]
    assert sent == []
    assert not paths.models_file().exists()


def test_connect_refreshes_runtime_context_after_the_model_loads(service):
    def metadata(name, seen):
        loaded = any(path == "/v1/responses" for path, _, _ in seen)
        return {"owned_by": "llamacpp", "context_length": 262144,
                **({"meta": {"n_ctx": 65536, "n_ctx_train": 262144}}
                   if loaded else {})}

    with FakeServer(models=["local"], model_metadata=metadata) as server:
        found = service.probe_message({"url": server.url})
        assert found["models"] == [{
            "id": "local", "context_window": None, "context_reported_on_load": True,
        }]
        reply = service.connect_message(
            {"name": "mine", "url": server.url, "model": "local"},
        )
        assert [request[0] for request in server.seen] == [
            "/v1/models", "/v1/models", "/v1/responses", "/v1/models",
        ]
    assert reply["ok"]
    assert servers.resolve("mine/local")[0].context_window == 65536
    assert toml(paths.models_file())["mine"] == {"title": "mine", "url": server.url}


def test_live_meta_beats_generic_context_fields_when_listed():
    from components.model import connect

    def metadata(name, seen):
        return {"owned_by": "llamacpp", "context_length": 262144,
                "meta": {"n_ctx": 32768}}

    with FakeServer(models=["local"], model_metadata=metadata) as server:
        found = connect.listing(server.url, "none")
    assert found[0]["context_window"] == 32768


def test_ollamas_window_is_written_under_its_name(service):
    with FakeServer(models=["orchid:9b"]) as server:
        paths.models_file().write_text(f'[ollama]\nurl = "{server.url}"\n')
        reply = service.connect_message({"name": "ollama", "model": "orchid:9b",
                                   "context_window": 32768})
    assert reply["ok"], reply
    # A bare name, as sessions name Ollama's models
    assert reply["model"] == "orchid:9b"
    assert toml(paths.models_file())["ollama"] == {
        "url": server.url, "context_windows": {server.url: {"orchid:9b": 32768}},
    }


def test_a_second_model_with_its_own_window_gets_a_line_of_its_own(service):
    with FakeServer(models=["small", "big"]) as server:
        first = {"name": "mine", "url": server.url, "model": "small",
                 "context_window": 4096}
        assert service.connect_message(first)["ok"]
        reply = service.connect_message({**first, "model": "big",
                                         "context_window": 65536})
    assert reply["ok"], reply
    mine = toml(paths.models_file())["mine"]
    assert "context_window" not in mine
    assert mine["context_windows"] == {server.url: {"small": 4096, "big": 65536}}


def test_a_failed_test_call_saves_nothing(service):
    with FakeServer(broken=True) as server:
        reply = service.connect_message({"name": "mine", "url": server.url,
                                   "key": "sk-x", "model": "small",
                                   "context_window": 4096})
    assert not reply["ok"] and "test call" in reply["error"]
    assert "sk-x" not in reply["error"]
    assert not paths.models_file().exists()
    assert not paths.auth_file().exists()
    assert the_default() is None


def test_a_server_that_lists_nothing_is_proven_by_the_call_alone(service):
    with FakeServer(unlisted=True) as server:
        reply = service.connect_message({"name": "mine", "url": server.url,
                                   "model": "small", "context_window": 4096})
    assert reply["ok"], reply


def test_a_later_model_is_the_default_only_when_asked(service):
    with FakeServer(models=["a", "b", "c"]) as server:
        base = {"name": "mine", "url": server.url, "context_window": 4096}
        service.connect_message({**base, "model": "a"})
        later = service.connect_message({**base, "model": "b"})
        assert the_default() == "mine/a" and not later["default"]
        asked = service.connect_message({**base, "model": "c", "default": True})
    assert asked["default"] and the_default() == "mine/c"


@pytest.mark.parametrize("request_, said", [
    ({"url": "http://x/v1", "model": "m"}, "name"),
    ({"name": "Has Space", "url": "http://x/v1", "model": "m"}, "name"),
    ({"name": "mine", "model": "m", "context_window": 1}, "url"),
    ({"name": "mine", "url": "http://x/v1"}, "model"),
    ({"name": "mine", "url": "http://x/v1", "model": "m", "context_window": 0},
     "context window"),
    ({"name": "deepseek", "key": "", "model": "swift"}, "key"),
])
def test_what_connect_needs_is_said(service, request_, said):
    reply = service.connect_message(request_)
    assert not reply["ok"] and said in reply["error"]


# ------------------------------------------------------------- disconnect


def test_disconnect_takes_back_the_key_the_table_and_the_default(service):
    paths.models_file().write_text("# kept\n[other]\nurl = \"http://o/v1\"\n"
                                   "context_window = 1\n")
    with FakeServer(key="sk-k") as server:
        service.connect_message({"name": "mine", "url": server.url, "key": "sk-k",
                           "model": "small", "context_window": 4096})
    reply = service.disconnect_message({"name": "mine"})
    assert reply["ok"] and reply["default_unset"]
    assert "mine" not in toml(paths.models_file())
    assert "other" in toml(paths.models_file())
    assert paths.models_file().read_text().startswith("# kept\n")
    assert saved_model_key("mine") is None
    assert the_default() is None


def test_a_disconnected_catalog_server_stays_listed_without_its_key(service):
    seed_model_key("deepseek", "sk-there")
    service.disconnect_message({"name": "deepseek"})
    rows = {row["name"]: row for row in service.servers_message({})["servers"]}
    assert rows["deepseek"]["key_state"] == "missing"


@pytest.mark.parametrize("header", [
    "[deepseek] # mine", '["deepseek"]', "[ deepseek ]  # spaced",
])
def test_a_table_with_a_comment_or_quotes_is_replaced_not_doubled(header):
    from components.model.connect import replaced
    text = f'{header}\nurl = "old"\n\n[other]\na = 1\n'
    done = replaced(text, "deepseek", '[deepseek]\nurl = "new"')
    data = tomllib.loads(done)
    assert data["deepseek"] == {"url": "new"}
    assert data["other"] == {"a": 1}


def test_keys_and_models_files_state_their_format(no_keys):
    from components.model import connect, servers
    connect.set_key("deepseek", "sk-new")
    connect.save_server("mine", {"url": "http://m/v1"})
    assert toml(paths.models_file())["file_format"] == servers.MODELS_FILE_FORMAT
    connect.set_key("deepseek", "sk-newer")
    assert json.loads(paths.auth_file().read_text())["file_format"] == custody.FILE_FORMAT
    assert stat.S_IMODE(paths.auth_local_file().stat().st_mode) == 0o600


def test_readiness_uses_local_evidence_and_distinguishes_repair_from_an_outage(service, monkeypatch):
    from first_party import discover
    reply = service.servers_message({})
    assert reply["readiness"] == "no_usable_route"
    setup = {row["name"]: row["setup"] for row in reply["servers"]}
    assert setup["openai_chatgpt"] == "sign_in"
    assert setup["google"] == "api_key"
    assert {name for name, kind in setup.items() if kind == "local"} == {"ollama", "lm_studio", "llama_cpp"}
    config = settings.Config()
    config.set("model", "deepseek/swift")
    assert service.servers_message({})["readiness"] == "default_needs_repair"
    with monkeypatch.context() as patch:
        def locked():
            raise servers.ModelServerError("locked")

        patch.setattr(servers, "read_keys", locked)
        assert service.servers_message({})["readiness"] == "temporarily_unverified"
    config.set("model", None)
    seed_model_key("deepseek", "synthetic-key")
    discover("deepseek")
    assert service.servers_message({})["readiness"] == "routes_without_default"
    config.set("model", "deepseek/swift")
    assert service.servers_message({})["readiness"] == "ready"
    from components.model import connect
    def down(*args, **kwargs):
        raise connect.ConnectError("unavailable")

    monkeypatch.setattr(connect, "listing", down)
    service.models_message({"server": "deepseek"})
    last = service.servers_message({})
    assert last["readiness"] == "temporarily_unverified"
    assert last["default"] == "deepseek/swift"


def test_setup_treats_a_standalone_family_name_as_distinct_from_a_subtier(service):
    # A private server can give a deployment any name. A suffix needs a family.
    with FakeServer(models=["small"], windows={"small": 131072}) as host:
        paths.models_file().write_text(
            f'[trial]\nurl = "{host.url}"\ncontext_window = 131072\napi = "chat_completions"\n',
            encoding="utf-8",
        )
        choices = service.probe_message({"name": "trial"})["models"]
        assert [(row["id"], row["recommended"], row["in_picker"]) for row in choices] == [
            ("small", True, True)
        ]
        assert service.connect_message({"name": "trial", "model": "small", "default": True})["ok"]
        assert service.servers_message({})["default"] == "trial/small"
        assert [body["model"] for path, _, body in host.seen if path.endswith("/chat/completions")] == ["small"]


def test_discovery_prefers_a_real_flagship_unless_the_user_chose_otherwise(service):
    from components.model import picker

    from first_party import chat_metadata
    with FakeServer(models=["legacy", "prism", "prism-small"], model_metadata=chat_metadata) as server:
        paths.models_file().write_text(f'[openai]\nurl = "{server.url}"\n', encoding="utf-8")
        def preferred():
            reply = service.probe_message({"name": "openai"})
            return [row["id"] for row in reply["models"] if row["recommended"]]

        assert preferred() == ["prism"]
        assert picker.save("openai", None, ["openai/unavailable", "openai/legacy"]) is None
        before = paths.config_file().read_bytes()
        assert preferred() == ["legacy"]
        assert paths.config_file().read_bytes() == before
        assert not service.connect_message({"name": "openai", "model": "missing", "default": True})["ok"]
        assert paths.config_file().read_bytes() == before
        paths.models_file().write_text(f'[llama_cpp]\nurl = "{server.url}"\n', encoding="utf-8")
        row = next(row for row in service.servers_message({})["servers"] if row["name"] == "llama_cpp")
        assert row["setup"] == "connected"


@pytest.mark.parametrize("override", [False, True])
def test_proposed_directory_selects_chat_before_test_unless_overridden(service, override):
    def chat(name, seen):
        return {"context_window": 64000, "supported_endpoints": ["/v1/chat/completions"]}

    with FakeServer(models=["fresh"], key="fresh-key", model_metadata=chat) as host:
        if override:
            paths.models_file().write_text(
                f'[mine]\nurl="{host.url}"\napi="responses"\n', encoding="utf-8",
            )
        request = {"name": "mine", "url": host.url, "key": "fresh-key"}
        assert service.probe_message(request)["models"][0]["id"] == "fresh"
        result = service.connect_message({**request, "model": "fresh"})
        assert result["ok"], result
        method = "responses" if override else "chat/completions"
        assert [path for path, _, body in host.seen if body] == [f"/v1/{method}"]
        resolved, _ = servers.resolve("mine/fresh", refresh=False)
        assert resolved.api.NAME == method.replace("/", "_")
        assert resolved.context_window == 64000
