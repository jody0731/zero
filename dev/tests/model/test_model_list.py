"""The server's `model/list` message (model/service.py): every server ZERO can reach,
asked for its models through the standard /v1/models, so any face (the CLI's
/model menu today) lists them from the server. Servers are fake ones on
localhost (fake_server.py)."""

import socket
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from credential_fixtures import seed_model_key
from fake_server import FakeServer

import paths as where
import components.model.servers as servers
from apps.tui import controller
from server.main import build_runtime
from server.server import Server
from components.model import service
from components.model.service import ModelService
from protocol import messages


def closed_port():
    """A localhost address nothing answers at."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return f"http://127.0.0.1:{s.getsockname()[1]}/v1"


@pytest.fixture
def no_keys(monkeypatch):
    for name in servers.key_envs():
        monkeypatch.delenv(name, raising=False)


def listed(reply):
    return {row["server"]: row for row in reply["servers"]}


def test_each_reachable_server_lists_its_models_by_zeros_names(no_keys):
    with FakeServer(models=["small", "big"]) as mine, \
            FakeServer(models=["orchid:9b"]) as ollama:
        where.models_file().write_text(
            f'[myserver]\nurl = "{mine.url}"\ncontext_window = 4096\n'
            f'[ollama]\nurl = "{ollama.url}"\ncontext_window = 32768\n'
        )
        reply = ModelService().models_message({})
    assert reply["ok"]
    rows = listed(reply)
    assert rows["myserver"]["models"] == ["myserver/small", "myserver/big"]
    # Ollama's models keep their bare names, as sessions name them
    assert rows["ollama"]["models"] == ["orchid:9b"]
    assert rows["ollama"]["title"] == "Ollama (on this computer)"
    assert mine.seen[-1][0] == "/v1/models"


def test_a_server_without_its_key_isnt_asked(no_keys):
    where.models_file().write_text(f'[ollama]\nurl = "{closed_port()}"\n')
    rows = listed(ModelService().models_message({}))
    # Not connected: DeepSeek and the rest of the catalog need a key
    assert "deepseek" not in rows and "openai" not in rows


def test_a_keyed_server_is_asked_with_its_key(no_keys):
    with FakeServer(models=["m"], key="sk-mine") as mine:
        where.models_file().write_text(
            f'[myserver]\nurl = "{mine.url}"\ncontext_window = 4096\n'
            f'[ollama]\nurl = "{closed_port()}"\n'
        )
        seed_model_key("myserver", "sk-mine", mine.url)
        rows = listed(ModelService().models_message({}))
    assert rows["myserver"]["models"] == ["myserver/m"]
    assert mine.seen[-1][1] == "Bearer sk-mine"


def test_a_server_that_doesnt_answer_says_so_and_the_rest_still_list(no_keys):
    with FakeServer(models=["m"]) as mine:
        where.models_file().write_text(
            f'[myserver]\nurl = "{mine.url}"\ncontext_window = 4096\n'
            f'[ollama]\nurl = "{closed_port()}"\n'
        )
        rows = listed(ModelService().models_message({}))
    assert rows["myserver"]["models"] == ["myserver/m"]
    assert rows["ollama"]["models"] == [] and rows["ollama"]["error"]


def test_a_broken_models_toml_is_said_not_raised(no_keys):
    where.models_file().write_text("[myserver\n")
    reply = ModelService().models_message({})
    assert not reply["ok"] and "models.toml" in reply["error"]


def test_the_message_only_looks_and_any_face_may_send_it(paths, no_keys):
    assert messages.request("model/list")
    where.models_file().write_text(f'[ollama]\nurl = "{closed_port()}"\n')
    zero = Server(build_runtime(paths, model="scripted"), paths)
    reply = zero.answer({"message": "model/list"})
    assert reply["ok"] and "ollama" in listed(reply)


def test_the_clis_menu_lists_the_servers_models_after_the_default():
    reply = {"ok": True, "servers": [
        {"server": "ollama", "models": ["orchid:9b"]},
        {"server": "myserver", "models": ["myserver/a", "myserver/b"]},
        {"server": "down", "models": [], "error": "no answer"},
    ]}
    served = controller.served_models(reply)
    assert served == ["orchid:9b", "myserver/a", "myserver/b"]
    assert controller.model_choices("myserver/b", [], served) == [
        "myserver/b", "orchid:9b", "myserver/a",
    ]
    # A server that can't list (older, or a broken file) lists nothing
    assert controller.served_models({"ok": False, "error": "x"}) == []


def test_a_picker_refreshes_an_aged_directory_with_the_same_key(no_keys, monkeypatch):
    now = 100.0
    from components.model import directory as reports
    monkeypatch.setattr(service, "monotonic", lambda: now)
    monkeypatch.setattr(reports, "monotonic", lambda: now)
    monkeypatch.setattr(reports, "time", lambda: now)
    with FakeServer(models=["one"], key="synthetic-existing") as model:
        where.models_file().write_text(f'[mine]\nurl = "{model.url}"\n')
        seed_model_key("mine", "synthetic-existing", model.url)
        directory = ModelService()
        picker = {"server": "mine", "cached": True}

        def choices(request):
            return listed(directory.models_message(request))["mine"]["models"]

        assert choices(picker) == ["mine/one"]
        model.models = ["two"]
        now += service.DIRECTORY_FRESH_SECONDS - 1
        assert choices(picker) == ["mine/one"]
        now += 1
        assert choices(picker) == ["mine/two"]
        model.models = []
        assert choices({"server": "mine"}) == []
        assert choices(picker) == []
        assert model.seen == [("/v1/models", "Bearer synthetic-existing", None)] * 3


@pytest.mark.parametrize("change,answer", [("synthetic-new", ["mine/new"]), (None, [])])
def test_a_late_directory_does_not_replace_a_key_change(no_keys, change, answer):
    entered, release = threading.Event(), threading.Event()

    def models(header):
        if header == "Bearer synthetic-old":
            entered.set()
            assert release.wait(4)
            return ["old"]
        assert header == "Bearer synthetic-new"
        return ["new"]

    with FakeServer(models_for_key=models) as model, ThreadPoolExecutor() as workers:
        where.models_file().write_text(
            f'[mine]\nurl = "{model.url}"\nkey_env = "MINE_TEST_API_KEY"\n'
        )
        directory = ModelService()
        old = workers.submit(directory.set_key_message,
                             {"name": "mine", "key": "synthetic-old"})
        try:
            assert entered.wait(3)
            reply = directory.set_key_message({"name": "mine", "key": change})
            assert reply["ok"] and reply["directory"]["models"] == answer
        finally:
            release.set()
        assert old.result(timeout=5)["directory"]["models"] == answer
        reply = directory.models_message({"server": "mine", "cached": True})
        assert listed(reply)["mine"]["models"] == answer
        count = 1 if change is None else 2
        assert [path for path, _, _ in model.seen] == ["/v1/models"] * count


def test_rotated_cloud_slot_keeps_its_own_picker_and_auto_after_delayed_response(no_keys, monkeypatch):
    from components.model import directory

    entered, release = threading.Event(), threading.Event()

    def inventory(url, key, api, *, documents):
        if key == "older-fixture":
            entered.set()
            assert release.wait(5)
        suffix = "1" if key == "older-fixture" else "2"
        return [{"id": "chat" + suffix, "context_window": 5000},
                {"id": f"voice{suffix}-realtime", "reply_capable": False, "utilities": ["tts"]}]

    monkeypatch.setattr(directory, "rows", inventory)
    service = ModelService()
    with ThreadPoolExecutor() as workers:
        delayed = workers.submit(service.set_key_message, {"name": "openai", "key": "older-fixture"})
        try:
            assert entered.wait(3)
            current = service.set_key_message({"name": "openai", "key": "current-fixture"})
            assert current["directory"]["models"] == ["openai/chat2", "openai/voice2-realtime"]
            assert current["directory"]["picker"]["suggested"] == ["openai/chat2"]
            saved = servers.read_keys()["openai"]
            slot = saved["slot_id"]
            url = saved["url"]
            bound = directory.saved_connection("openai", url, slot)
            assert list(directory.inventory(bound)) == ["chat2", "voice2-realtime"]
        finally:
            release.set()
        late = delayed.result(timeout=5)["directory"]
        assert late["models"] == current["directory"]["models"]
        assert late["picker"] == current["directory"]["picker"]
    for _ in range(2):
        assert directory.saved_connection("openai", url, slot) == bound
        assert servers.utility_services("tts", refresh=False)["openai"].model == "voice2-realtime"
        directory._saved_reports.clear()
        directory._listings.clear()
        servers.invalidate_utilities()


@pytest.mark.parametrize("url", ["https://api.openai.com/v1", "http://rig.lan:8080/v1", "ssh://rig/8080/v1"])
def test_offline_browsing_survives_refresh_failure_for_this_account_only(url, no_keys, monkeypatch):
    from components.model import directory

    where.models_file().write_text(f'[mine]\nurl="{url}"\nkey_env="FIXTURE_KEY"\n')
    monkeypatch.setenv("FIXTURE_KEY", "fixture-a")
    directory.listing(url, "fixture-a", server="mine", fetch=lambda _: [
        {"id": "novel", "context_window": 64000}, {"id": "embed", "reply_capable": False},
    ])
    directory._saved_reports.clear()
    directory._listings.clear()

    def offline(*args, **kwargs):
        raise OSError("temporary outage")

    monkeypatch.setattr(directory, "rows", offline)
    monkeypatch.setattr(directory, "time", lambda: 10**11)
    app = ModelService()

    def browse(cached):
        return listed(app.models_message({"server": "mine", "cached": cached}))["mine"]

    assert browse(True)["models"] == ["mine/novel", "mine/embed"]
    failed = browse(False)
    assert "OSError" in failed["error"]
    assert failed["models"] == browse(True)["models"] == ["mine/novel", "mine/embed"]
    assert failed["picker"]["suggested"] == ["mine/novel"]
    monkeypatch.setenv("FIXTURE_KEY", "fixture-b")
    assert browse(True)["models"] == []
