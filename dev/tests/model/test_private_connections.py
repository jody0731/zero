"""The local directory is evidence, not a saved preference or an inference probe."""

import json
import socket
import subprocess
import sys
from threading import Event

import httpx2
import pytest

from components.model import connect, directory, discovery, servers
from components.model.providers import local
from components.model.apis import select_utility_service, transport
from components.model.apis.credentials import utility_api_key
from components.model.service import ModelService
from fake_server import FakeServer
from operating_system import model_links
import paths as locations
import settings


def local_catalog(monkeypatch, host):
    locations.models_file().unlink(missing_ok=True)
    for key in servers.key_envs():
        monkeypatch.delenv(key, raising=False)
    catalog = dict(servers.catalog())
    catalog["llama_cpp"] = {**catalog["llama_cpp"], "url": host.url}
    monkeypatch.setattr(servers, "catalog", lambda: catalog)
    monkeypatch.setattr(servers, "CACHE", {})
    monkeypatch.setattr(discovery, "endpoints", lambda: {"llama_cpp": (host.url, host.httpd.server_port)})


@pytest.fixture(autouse=True)
def actual_listener(monkeypatch, loopback_directory):
    monkeypatch.setattr(model_links, "listening", loopback_directory)


def test_default_ports_are_private_and_unique(paths):
    assert {name: port for name, (_, port) in discovery.endpoints().items()} == {
        "ollama": 11434, "lm_studio": 1234, "llama_cpp": 8080,
    }
    with socket.socket() as listener, socket.socket() as other:
        for sock in (listener, other):
            sock.bind(("127.0.0.1", 0))
        listener.listen()
        assert model_links.listening([listener.getsockname()[1], other.getsockname()[1]]) == {
            listener.getsockname()[1],
        }


def test_detected_directory_supplies_a_default_and_only_reported_utilities(monkeypatch, paths):
    def methods(model, seen):
        return {"supported_endpoints": ["/v1/chat/completions" if model == "small" else "/v1/audio/speech"]}

    with FakeServer(models=("small", "voice"), windows={"small": 8192}, model_metadata=methods) as host:
        local_catalog(monkeypatch, host)
        config = settings.Config()
        service = ModelService(config)
        try:
            service.begin()
            for future in service.local.pending.values():
                future.result(timeout=3)
            reply = service.servers_message({})
            assert reply["readiness"] == "ready" and reply["default"] == "llama_cpp/small"
            row = next(row for row in reply["servers"] if row["name"] == "llama_cpp")
            assert row["setup"] == "connected" and row["models"] == {"small": 8192}
            assert host.seen == [("/v1/models", None, None)]
            assert not locations.models_file().exists() and config()["model"] is None
            assert config.set("model", "different/selected") is None
            assert service.servers_message({})["default"] == "different/selected"
            choice, _ = select_utility_service(servers.utility_services("tts"), "other", "auto")
            assert (choice.name, choice.model, choice.source) == ("llama_cpp", "voice", "private")
            assert utility_api_key(choice, RuntimeError) == servers.NO_KEY
            assert "llama_cpp" not in servers.utility_services("image")
            assert len(host.seen) == 1
            monkeypatch.setattr(model_links, "listening", lambda ports: set())
            service.local.last_scan -= 3
            service.local.refresh()
            assert not service.local.snapshot()
            assert "llama_cpp" not in servers.utility_services("tts")
        finally:
            service.shutdown()


def test_status_reuses_detected_model_and_capabilities_until_verify(paths, monkeypatch):
    from server.main import build_runtime
    from server.server import Server

    def methods(model, seen):
        return {"supported_endpoints": ["/v1/chat/completions" if model == "small" else "/v1/audio/speech"]}

    with FakeServer(models=("small", "voice"), windows={"small": 8192}, model_metadata=methods) as host:
        local_catalog(monkeypatch, host)
        runtime = build_runtime(paths)
        server = Server(runtime, paths)
        service = runtime.services["models"]
        try:
            service.begin()
            for job in service.local.pending.values():
                job.result(timeout=3)
            request = {"message": "server/status", "source": "cli", "draft": {"network": "off"}}
            for _ in range(3):
                report = server.answer(request)
                assert [row["state"] for row in report["core"]] == ["live", "live"]
                tts = next(row for row in report["extensions"] if row["id"] == "tts")
                assert tts["state"] == "live" and "Auto" in tts["detail"]
                assert "small" in report["core"][0]["detail"]
            assert host.seen == [("/v1/models", None, None)]
            verified = server.answer({**request, "verify": True})
            assert verified["core"] == report["core"]
            assert host.seen == [("/v1/models", None, None)] * 2
            monkeypatch.setattr(model_links, "listening", lambda ports: set())
            verified = server.answer({**request, "verify": True})
            assert verified["core"][0]["state"] != "live"
        finally:
            service.shutdown()


def test_open_port_alone_does_not_route_and_a_slow_listing_does_not_stall(monkeypatch, paths):
    unblock = Event()
    with FakeServer() as host:
        local_catalog(monkeypatch, host)
        service = ModelService(settings.Config())
        def slow(*args, **kwargs):
            assert unblock.wait(3)
            return []
        monkeypatch.setattr(local, "listing", slow)
        try:
            service.begin()
            assert not next(iter(service.local.pending.values())).done()
            assert service.servers_message({})["discovering"]
            assert service.default() is None
            unblock.set()
            for future in service.local.pending.values():
                future.result(timeout=2)
            assert service.servers_message({})["readiness"] == "no_usable_route"
            assert not service.servers_message({})["discovering"]
        finally:
            unblock.set()
            service.shutdown()


def test_inflight_refresh_keeps_the_connected_model_and_utility_until_replaced(monkeypatch, paths):
    entered, resume = Event(), Event()
    previous = [
        {"id": "small", "context_window": 8192},
        {"id": "voice", "supported_methods": ["/v1/audio/speech"], "reply_capable": False},
    ]

    def refresh(*args, **kwargs):
        entered.set()
        assert resume.wait(3)
        return [{"id": "other", "context_window": 32768}]

    with FakeServer() as host:
        local_catalog(monkeypatch, host)
        service = ModelService(settings.Config())
        try:
            monkeypatch.setattr(local, "listing", lambda *a, **kw: previous)
            service.begin()
            for job in service.local.pending.values():
                job.result(timeout=3)
            monkeypatch.setattr(local, "listing", refresh)
            service.local.last_scan -= 3
            service.local.refresh()
            assert entered.wait(2)
            assert service.default() == "llama_cpp/small"
            assert servers.utility_services("tts")["llama_cpp"].model == "voice"
            resume.set()
            for job in service.local.pending.values():
                job.result(timeout=3)
            assert service.default() == "llama_cpp/other"
            assert "llama_cpp" not in servers.utility_services("tts")
        finally:
            resume.set()
            service.shutdown()


@pytest.mark.parametrize("url", ["ssh://rig/11434/v1", "http://rig.lan:8080/v1"])
def test_status_uses_only_this_remote_directory_after_restart_and_refreshes_before_auto(
    paths, monkeypatch, url,
):
    from server.main import build_runtime
    from server.server import Server

    (paths.home / "models.toml").write_text(f'[rig]\nurl="{url}"\n', encoding="utf-8")
    (paths.home / "config.toml").write_text('model="rig/small"\nsearch_service="off"\n', encoding="utf-8")
    models = [{"id": "small", "context_window": 8192},
              {"id": "voice", "supported_methods": ["/v1/audio/speech"]}]
    calls = []

    def listing(address, *args):
        calls.append(address)
        if not models:
            raise OSError("lost the remote connection")
        return list(models)

    monkeypatch.setattr(local, "listing", listing)
    directory.listing(url, servers.NO_KEY, server="rig")
    # A single-model report must preserve the directory's utility selections.
    directory.remember_model(url, "other", {"context_window": 4096})
    monkeypatch.setattr(directory, "_listings", {})
    monkeypatch.setattr(directory, "_saved_reports", {})
    assert not directory.utility_fields("different", url)
    assert not directory.utility_fields("rig", url.replace("rig", "other"))
    runtime = build_runtime(paths, config=settings.Config())
    server = Server(runtime, paths)

    def speech(verify, expected="live"):
        reply = server.answer({"message": "server/status", "source": "cli", "verify": verify})
        assert reply["core"][0]["state"] == expected
        return next(row for row in reply["extensions"] if row["id"] == "tts")

    try:
        saved = speech(False)
        assert saved["state"] == "live" and "rig" in saved["detail"]
        assert calls == [url]
        voice = models.pop()
        assert speech(True)["state"] == "off"
        assert calls == [url, url]
        directory._listings.clear()
        directory._saved_reports.clear()
        assert speech(False)["state"] == "off"
        models.append(voice)
        assert speech(True) == saved
        assert calls == [url] * 3
        models.clear()
        assert speech(True, expected="fault")["state"] == "fault"
        assert calls == [url] * 4
        # Failed discovery cannot silently redirect the next request elsewhere.
        choice, _ = select_utility_service(servers.utility_services("tts"), "rig", "auto")
        assert choice.name == "rig" and choice.model == "voice"
    finally:
        runtime.services["models"].shutdown()
        runtime.store.close()


def test_tags_and_metadata_skip_an_embedding_model_without_loading_it(monkeypatch):
    calls = []
    def handle(request):
        calls.append(request.url.path)
        if request.url.path == "/v1/models":
            return httpx2.Response(404)
        if request.url.path == "/api/tags":
            return httpx2.Response(200, json={"models": [{"name": "q-embedding:4b"}, {"name": "small"}]})
        assert request.url.path == "/api/show" and request.content == b'{"model":"small"}'
        return httpx2.Response(200, json={
            "model_info": {"text.context_length": 8192}, "capabilities": ["completion", "tools"],
        })
    monkeypatch.setattr(transport, "client", lambda *a, **kw: httpx2.Client(
        transport=httpx2.MockTransport(handle), trust_env=False,
    ))
    rows = local.listing("http://127.0.0.1:11434/v1", servers.NO_KEY, 1, local=True)
    assert [row["id"] for row in rows if discovery.directory.is_reply_capable(row)] == ["small"]
    assert rows[1]["context_window"] == 8192 and rows[1]["capabilities"]["tool_calling"]
    assert calls == ["/v1/models", "/api/tags", "/api/show"]


def test_ssh_directory_needs_a_single_destination_for_a_secret():
    with pytest.raises(connect.ConnectError, match="model port"):
        connect.probe_request({"url": "ssh://rig", "key": "test-only"})


@pytest.mark.parametrize("address", [
    "http://10.1.2.3:8080", "http://192.168.5.1:4444", "http://172.31.255.1:11434",
    "http://[fd01::a]:1234", "http://lab.lan:1234", "https://box.team.ts.net",
    "http://100.69.0.1:11434", "ssh://lab:222/8080/v1",
])
def test_remote_model_networks(address):
    assert transport.remote(address)


@pytest.mark.parametrize("address", [
    "ssh://-V", "ssh://a%20b", "ssh://user:secret@host", "ssh://host:0",
    "ssh://host/path", "ssh://host/65536", "ssh://host/0", "ssh://host#other",
    "ssh://host?foo", "ssh://alias\\other", "ssh://host:22/8080/other",
])
def test_invalid_forward_never_starts_ssh(address, monkeypatch):
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: pytest.fail("unexpected subprocess"))
    with pytest.raises(connect.ConnectError):
        connect.probe_request({"url": address})


def test_lan_probe_and_verified_chat_persist_the_logical_route(monkeypatch, paths):
    original = socket.getaddrinfo
    def resolve(name, *a, **kw):
        return original("127.0.0.1" if name in ("rig.lan", b"rig.lan") else name, *a, **kw)
    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    with FakeServer(windows={"small": 64000}) as host:
        url = f"http://rig.lan:{host.httpd.server_port}"
        reply = connect.probe_request({"url": url})
        assert reply["url"] == url + "/v1" and reply["models"][0]["context_window"] == 64000
        assert connect.connect({"name": "rig", "url": url, "model": "small"}) == "rig/small"
        assert [p for p, _, b in host.seen if b] == ["/v1/chat/completions"]
        assert servers.find("rig").url == reply["url"]
        assert servers.find("rig").api.NAME == "chat_completions"


# A standard input/output forwarder. The production transport, SDK,
# test call, socket lifecycle and model registry all run unmodified.
FORWARD = """
import os, socket, sys, threading
peer = socket.create_connection(('127.0.0.1', int(sys.argv[1])))
def pump():
    while data := os.read(0, 16384):
        peer.sendall(data)
threading.Thread(target=pump,daemon=True).start()
while data := peer.recv(16384):
    sys.stdout.buffer.write(data)
    sys.stdout.buffer.flush()
"""


def test_ssh_model_listing_call_disconnect_and_reconnect(paths, monkeypatch):
    commands = []
    children = []
    launch = subprocess.Popen
    with FakeServer(windows={"small": 8192}) as host:
        def forward(command, **options):
            commands.append(command)
            child = launch([sys.executable, "-I", "-c", FORWARD, str(host.httpd.server_port)], **options)
            children.append(child)
            return child

        monkeypatch.setattr(model_links.shutil, "which", lambda name: name)
        monkeypatch.setattr(model_links.subprocess, "Popen", forward)
        first = ModelService(settings.Config())
        try:
            probe = first.probe_message({"url": "ssh://rig:3022"})
            assert probe["url"] == "ssh://rig:3022/11434/v1"
            assert probe["models"][0]["id"] == "small"
            result = first.connect_message({"name": "remote", "url": probe["url"], "model": "small"})
            assert result == {"ok": True, "default": True, "model": "remote/small"}
            assert host.seen[-1][0] == "/v1/chat/completions"
            assert all(child.poll() is not None for child in children)
            assert servers.find("remote").url == probe["url"]
        finally:
            first.shutdown()
        second = ModelService(settings.Config())
        try:
            assert second.models_message({"server": "remote"})["servers"][0]["models"] == ["remote/small"]
            assert all(command[-2:] == ["--", "rig"] for command in commands)
            assert all(command[command.index("-W")+1] == "127.0.0.1:11434" for command in commands)
            assert all(command[command.index("-p")+1] == "3022" for command in commands)
            assert all("StrictHostKeyChecking=yes" in command for command in commands)
            assert all(command[0] == "ssh" for command in commands)
            assert second.disconnect_message({"name": "remote"})["ok"]
            assert servers.find("remote") is None
        finally:
            second.shutdown()
        assert len(commands) >= 4 and all(child.poll() is not None for child in children)
        assert not model_links._active


def test_finished_ssh_requests_reap_child_and_preserve_configured_alias(paths, monkeypatch):
    launch = subprocess.Popen
    children = []
    with FakeServer(models=("small",)) as host:
        def forward(command, **options):
            assert command[-2:] == ["--", "GPU-Box"]
            child = launch([sys.executable, "-I", "-c", FORWARD, str(host.httpd.server_port)], **options)
            children.append(child)
            return child

        monkeypatch.setattr(model_links.shutil, "which", lambda name: name)
        monkeypatch.setattr(model_links.subprocess, "Popen", forward)
        url = "ssh://GPU-Box:22/11434/v1"
        for _ in range(3):
            client = transport.client(url, timeout=3)
            assert client.get(url.lower() + "/models").status_code == 200
            assert not model_links._active and children[-1].poll() is not None
            del client
        assert len(children) == 3


def test_loopback_above_select_descriptor_limit(monkeypatch):
    import fcntl

    original = socket.socket
    monkeypatch.setattr(model_links, "monotonic", lambda: 1)
    with original() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        def high_socket(*args):
            with original(*args) as stream:
                return original(fileno=fcntl.fcntl(stream, fcntl.F_DUPFD_CLOEXEC, 1024))
        monkeypatch.setattr(socket, "socket", high_socket)
        port = listener.getsockname()[1]
        assert model_links.listening([port]) == {port}


def test_tool_descriptions_share_one_projection_during_listener_refresh(paths, monkeypatch):
    calls = []
    fields = directory.utility_fields

    def project(name, *args):
        calls.append(name)
        return fields(name, *args)

    with FakeServer(models=("voice",), model_metadata=lambda *_: {
        "supported_endpoints": ["/v1/audio/speech"],
    }) as host:
        local_catalog(monkeypatch, host)
        service = ModelService(settings.Config())
        try:
            service.begin()
            for task in service.local.pending.values():
                task.result(3)
            monkeypatch.setattr(directory, "utility_fields", project)
            servers.invalidate_utilities()
            for role in ("search", "image", "video", "tts", "stt"):
                servers.utility_services(role)
            assert calls == list(servers.table())

            def unexpected_wait(*args, **kwargs):
                pytest.fail("A tool description waited for background directory I/O")

            monkeypatch.setattr(discovery, "wait", unexpected_wait)
            service.local.last_scan -= 3
            assert servers.utility_services("tts")["llama_cpp"].model == "voice"
            for task in service.local.pending.values():
                task.result(3)
            assert len(host.seen) == 2
            monkeypatch.setattr(model_links, "listening", lambda ports: set())
            service.local.last_scan -= 3
            assert "llama_cpp" not in servers.utility_services("tts")
        finally:
            service.shutdown()


def test_auto_refreshes_restarted_listener_without_opening_settings(paths, monkeypatch):
    def methods(model, seen):
        return {"supported_endpoints": ["/v1/audio/speech"]}

    with FakeServer(models=("voice",), model_metadata=methods) as host:
        local_catalog(monkeypatch, host)
        online = {host.httpd.server_port}
        monkeypatch.setattr(model_links, "listening", lambda ports: online.copy())
        service = ModelService(settings.Config())
        try:
            service.begin()
            for task in service.local.pending.values():
                task.result(3)
            assert "llama_cpp" in servers.utility_services("tts")
            online.clear()
            service.local.last_scan -= 3600
            assert "llama_cpp" in servers.utility_services("tts", refresh=False)
            assert "llama_cpp" not in servers.utility_services("tts")
            online.add(host.httpd.server_port)
            service.local.last_scan -= 3600
            servers.utility_services("tts")
            for task in service.local.pending.values():
                task.result(3)
            assert "llama_cpp" in servers.utility_services("tts")
        finally:
            service.shutdown()


def test_metadata_deadline_replaces_three_model_cutoff(monkeypatch):
    def handle(request):
        if request.url.path == "/v1/models":
            return httpx2.Response(200, json={"data": [{"id": str(i)} for i in range(5)]})
        if json.loads(request.content)["model"] == "4":
            return httpx2.Response(200, json={"capabilities": ["completion"],
                                             "model_info": {"text.context_length": 8192}})
        return httpx2.Response(200, json={"capabilities": ["embedding"]})

    monkeypatch.setattr(transport, "client", lambda *a, **kw: httpx2.Client(
        transport=httpx2.MockTransport(handle), trust_env=False,
    ))
    rows = local.listing("http://127.0.0.1:11434/v1", servers.NO_KEY, 1, local=True)
    assert [row["id"] for row in rows if directory.is_reply_capable(row)] == ["4"]
    assert rows[-1]["context_window"] == 8192

    def expired(*args):
        raise httpx2.ReadTimeout("metadata")

    monkeypatch.setattr(local, "_limits", expired)
    with pytest.raises(local.MetadataTimeout):
        local.listing("http://127.0.0.1:11434/v1", servers.NO_KEY, 1, local=True)


@pytest.mark.parametrize("first", ["windowless", "empty", "unavailable", "embedding"])
def test_local_preference_continues_past_inconclusive_metadata(monkeypatch, paths, first):
    seen = []

    def handle(request):
        if request.url.path == "/v1/models":
            return httpx2.Response(200, json={"data": [{"id": "maybe"}, {"id": "chat"}]})
        assert request.url.path == "/api/show"
        model = json.loads(request.content)["model"]
        seen.append(model)
        if model == "maybe":
            if first == "unavailable":
                return httpx2.Response(404)
            if first == "empty":
                return httpx2.Response(200, json={})
            role = "embedding" if first == "embedding" else "completion"
            return httpx2.Response(200, json={"capabilities": [role]})
        return httpx2.Response(200, json={
            "capabilities": ["completion", "tools"], "model_info": {"text.context_length": 8192},
        })

    monkeypatch.setattr(transport, "client", lambda *a, **kw: httpx2.Client(
        transport=httpx2.MockTransport(handle), trust_env=False,
    ))
    monkeypatch.setattr(model_links, "listening", lambda ports: {11434})
    active = discovery.LocalServers()
    try:
        active.refresh(verify=True)
        assert seen == ["maybe", "chat"]
        candidates = active.snapshot()["ollama"]
        assert candidates["chat"] == 8192
        assert ("maybe" in candidates) is (first != "embedding")
        assert active.preferred() == connect.full_name("ollama", "chat")
    finally:
        active.shutdown()


@pytest.mark.parametrize("address", ["http://127.0.0.1:1234/v1", "ssh://GPU-Box/1234/v1"])
def test_studio_inventory_supplies_loaded_windows_and_vision(monkeypatch, address):
    routes = []

    def handle(request):
        path = request.url.path.removeprefix("/1234")
        routes.append(path)
        if path == "/v1/models":
            return httpx2.Response(200, json={"data": [{"id": "small"}, {"id": "vision"}]})
        assert path == "/api/v0/models"
        return httpx2.Response(200, json={"data": [
            {"id": "small", "type": "embeddings", "max_context_length": 512},
            {"id": "vision", "type": "vlm", "max_context_length": 32768, "loaded_context_length": 8192},
        ]})

    monkeypatch.setattr(transport, "client", lambda *a, **kw: httpx2.Client(
        transport=httpx2.MockTransport(handle), trust_env=False,
    ))
    rows = directory.listing(address, servers.NO_KEY, server="lm_studio", reply_only=False)
    assert not directory.is_reply_capable(rows[0])
    assert rows[1]["context_window"] == 8192 and rows[1]["capabilities"]["input"]["image"]
    assert routes == ["/v1/models", "/api/v0/models"]


@pytest.mark.parametrize("empty_v0", [True, False])
def test_studio_loaded_window_beats_training_maximum(monkeypatch, empty_v0):
    routes = []
    def handle(request):
        routes.append(request.url.path)
        if request.url.path == "/v1/models":
            data = {"data": [{"id": "chat", "max_context_length": 131072}]}
        elif request.url.path == "/api/v0/models":
            data = {"data": [] if empty_v0 else [{"id": "chat", "loaded_context_length": 8192}]}
        else:
            assert request.url.path == "/api/v1/models"
            data = {"models": [{"key": "chat", "loaded_instances": [{"config": {"context_length": 8192}}]}]}
        return httpx2.Response(200, json=data)

    monkeypatch.setattr(transport, "client", lambda *a, **kw: httpx2.Client(
        transport=httpx2.MockTransport(handle), trust_env=False,
    ))
    row, = local.listing("http://127.0.0.1:1234/v1", "none", 1, local=True)
    assert row["context_window"] == 8192
    assert ("/api/v1/models" in routes) == empty_v0


@pytest.mark.parametrize("url", ["ssh://rig/11434/v1", "http://rig.lan:11434/v1"])
def test_private_probe_and_lazy_metadata_are_isolated_by_account(paths, monkeypatch, url):
    (paths.home / "models.toml").write_text(
        f'[rig]\nurl="{url}"\nsupports_model_show=true\n', encoding="utf-8",
    )
    seen = []

    def inventory(address, key, seconds):
        return [{"id": "chat", "context_window": None},
                {"id": "voice-" + key[-1], "supported_methods": ["/v1/audio/speech"]}]

    def show(request):
        account = request.headers["authorization"][-1]
        seen.append(account)
        return httpx2.Response(200, json={
            "model_info": {"context_length": 64000 if account == "a" else 8192},
            "capabilities": ["completion", "vision"] if account == "a" else ["completion"],
        })

    monkeypatch.setattr(local, "listing", inventory)
    monkeypatch.setattr(local, "transport_client", lambda *a, **k: httpx2.Client(
        transport=httpx2.MockTransport(show),
    ))
    connect.set_key("rig", "fixture-a")

    def check(account, online):
        model, _ = servers.resolve("rig/chat", check_endpoint=online, refresh=False)
        assert model.context_window == (64000 if account == "a" else 8192)
        assert model.capabilities.input.image is (account == "a")
        assert servers.utility_services("tts", refresh=False)["rig"].model == "voice-" + account

    check("a", True)
    before = directory.windows_file().read_bytes()
    assert connect.probe_request({"name": "rig", "url": url, "key": "fixture-b"})["models"]
    assert directory.windows_file().read_bytes() == before
    check("a", False)
    connect.set_key("rig", "fixture-b")
    check("b", True)
    directory._listings.clear()
    directory._saved_reports.clear()
    servers.invalidate_utilities()
    check("b", False)
    assert seen == ["a", "b"]


@pytest.mark.parametrize("status", [404, 405])
def test_missing_show_route_is_not_shared_between_keys(status):
    url = f"http://rig.lan:{status}/v1"
    calls = []

    def show(request):
        calls.append(request.headers["authorization"])
        return (httpx2.Response(status, json={}) if len(calls) == 1 else
                httpx2.Response(200, json={"model_info": {"context_length": 8192}}))

    wire = httpx2.MockTransport(show)
    assert local.show_model(url, "chat", "first", transport=wire) is None
    assert local.show_model(url, "chat", "first", transport=wire) is None
    assert local.show_model(url, "chat", "second", transport=wire)["context_window"] == 8192
    assert calls == ["Bearer first", "Bearer second"]


@pytest.mark.parametrize("url, flag", [
    ("http://127.0.0.1:11435/v1", "supports_model_show"),
    ("http://127.0.0.1:11435/v1", "local_discovery"),
    ("http://rig.lan:11434/v1", None),
    ("ssh://rig/11434/v1", None),
    ("http://localhost:11434/v1", None),
])
def test_ollama_resolves_each_selected_model_without_scanning_the_roster(paths, monkeypatch, url, flag):
    from types import SimpleNamespace

    local.clear_show_cache()
    name = "ollama" if "localhost" in url else "mine"
    (paths.home / "models.toml").unlink(missing_ok=True)
    if name == "mine":
        config = f'[mine]\nurl="{url}"\n' + (f"{flag}=true\n" if flag else "")
        (paths.home / "models.toml").write_text(config, encoding="utf-8")
    windows = {"first": 4096, "second": 8192, "third": 16384, "fourth": 32768, "spare": 65536}
    probes = []

    def handle(request):
        path = request.url.path.removeprefix("/11434")
        if path == "/v1/models":
            return httpx2.Response(200, json={"data": [{"id": model} for model in windows]})
        assert path == "/api/show"
        model = json.loads(request.content)["model"]
        probes.append(model)
        return httpx2.Response(200, json={"model_info": {"context_length": windows[model]},
                                          "capabilities": ["completion", "vision"]})

    def client(*args, **kwargs):
        return httpx2.Client(transport=httpx2.MockTransport(handle), trust_env=False)

    monkeypatch.setattr(local, "transport_client", client)
    monkeypatch.setattr(transport, "client", client)
    monkeypatch.setattr(directory, "server_version", lambda url: (1, 0, 0))
    calls = []
    monkeypatch.setattr(connect, "test_call", lambda url, key, model, *a, **kw: calls.append(model))
    if flag:
        assert len(connect.listing(url, servers.NO_KEY, server=name, cached=True)) == len(windows)
        assert probes == []
    assert connect.probe_request({"name": name})["models"][1]["context_window"] is None
    assert probes == ["first"]
    assert connect.window_request({"name": name, "model": "second"})["context_window"] == 8192
    assert connect.window_request({"url": url, "model": "second"})["context_window"] == 8192
    assert connect.connect({"name": name, "url": url, "model": "third"}) == connect.full_name(name, "third")
    assert calls == ["third"]
    service = ModelService()
    service.runtime = SimpleNamespace(make_session=None)
    service.validate_model_selection(connect.full_name(name, "fourth"))
    assert probes.count("fourth") == probes.count("second") == probes.count("third") == 1
    assert "spare" not in probes
    directory._listings.clear()
    directory._saved_reports.clear()
    local.clear_show_cache()
    count = len(probes)
    for model in ("second", "third", "fourth"):
        route, _ = servers.resolve(connect.full_name(name, model), refresh=False)
        assert route.context_window == windows[model]
        assert route.capabilities.input.image is True
    assert len(probes) == count


@pytest.mark.parametrize("first_window", [4096, None])
def test_ollama_rechecks_selected_metadata_after_restart_and_expiry(paths, monkeypatch, first_window):
    (paths.home / "models.toml").unlink(missing_ok=True)
    url = servers.table()["ollama"]["url"]
    clock = 1234
    window = 64000
    shows = []

    def handle(request):
        if request.url.path == "/v1/models":
            return httpx2.Response(200, json={"data": [
                {"id": "first", "context_window": first_window}, {"id": "selected"},
            ]})
        assert request.url.path == "/api/show"
        model = json.loads(request.content)["model"]
        if model == "first":
            return httpx2.Response(200, json={"model_info": {"context_length": 4096}})
        assert model == "selected"
        shows.append(window)
        if window is None:
            raise httpx2.ConnectError("offline")
        return httpx2.Response(200, json={
            "model_info": {"context_length": window},
            "capabilities": ["completion", "vision"] if window == 64000 else ["completion"],
        })

    def client(*args, **kwargs):
        return httpx2.Client(transport=httpx2.MockTransport(handle), trust_env=False)

    def restart():
        directory._saved_reports.clear()
        directory._listings.clear()
        local.clear_show_cache()

    def selected(*, live):
        route, _ = servers.resolve("selected", check_endpoint=live, refresh=False)
        return route.context_window, route.capabilities.input.image

    monkeypatch.setattr(local, "monotonic", lambda: clock)
    monkeypatch.setattr(local, "transport_client", client)
    monkeypatch.setattr(transport, "client", client)
    monkeypatch.setattr(directory, "server_version", lambda url: (1, 0, 0))
    restart()
    assert selected(live=True) == (64000, True)
    window = 8192
    restart()
    assert len(connect.listing(url, servers.NO_KEY, server="ollama", cached=True)) == 2
    assert selected(live=False) == (64000, True)
    assert shows == [64000]
    assert selected(live=True) == (8192, False)
    assert selected(live=True) == (8192, False)
    assert shows == [64000, 8192]

    window = 16384
    clock += local.SHOW_FRESH_SECONDS
    assert connect.window_request({"name": "ollama", "model": "selected"})["context_window"] == 16384
    assert selected(live=True) == (16384, False)
    window = None
    restart()
    assert selected(live=True) == (16384, False)
    assert shows == [64000, 8192, 16384, None]
