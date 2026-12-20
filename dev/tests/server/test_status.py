"""The four surfaces consume one user-only capability report from the server."""

from contextlib import contextmanager, nullcontext
import json
import subprocess
import sys
import threading
import time

import pytest

from client.connection import Connection, ProtocolError
from components.mcp_servers import listed
from components.model import servers
from components.model import status as model_status
from components.sandbox import check
from core.attribution import Actor
from operating_system import InteractiveTerminal, model_links
from server.main import build_runtime
from server.server import Server
import settings


@contextmanager
def running(paths):
    service = Server(build_runtime(paths, config=settings.Config()), paths)
    ready = threading.Event()
    thread = threading.Thread(target=service.serve, kwargs={"ready": ready})
    thread.start()
    try:
        assert ready.wait(10)
        yield Connection(paths, source="cli"), service
    finally:
        service.stop()
        thread.join(12)
        assert not thread.is_alive()


def index(reply):
    assert reply["ok"]
    assert [row["id"] for row in reply["core"]] == ["reasoning", "shell"]
    assert [row["id"] for row in reply["extensions"][:7]] == [
        "search", "stt", "tts", "image", "video", "browser", "desktop",
    ]
    rows = reply["core"] + reply["extensions"]
    assert all(row["state"] in {"live", "off", "fault"} for row in rows)
    assert all(row["page"] and row["detail"] and row["name"] for row in rows)
    result = {row["id"]: row for row in rows}
    assert len(result) == len(rows)
    return result


def local(paths):
    (paths.home / "models.toml").write_text(
        '[example]\nurl = "http://127.0.0.1:1/v1"\ncontext_window = 8192\n', encoding="utf-8")
    (paths.home / "config.toml").write_text(
        'model = "example/small"\nnetwork = "on"\n', encoding="utf-8")


def test_default_draft_and_session_are_distinct_and_read_only(paths, tmp_path, monkeypatch):
    local(paths)
    with running(paths) as (client, server):
        sid = client.start("Scope", workspace=str(tmp_path), network="on")["session"]

        def unexpected(*args, **kwargs):
            pytest.fail("A passive request attempted discovery or inference")

        monkeypatch.setattr(model_links, "listening", unexpected)
        monkeypatch.setattr(servers, "api_key", unexpected)
        monkeypatch.setattr(model_status, "handshakes", unexpected)
        monkeypatch.setattr(check, "check_sandbox", unexpected)
        monkeypatch.setattr(server.runtime.services["models"], "models_message", unexpected)
        reply = client.status()
        default = index(reply)
        assert not reply["verified"]
        assert default["reasoning"]["state"] == default["shell"]["state"] == "live"
        assert "small" in default["reasoning"]["detail"]
        assert "PTY" in default["shell"]["detail"]
        draft = index(client.status(draft={"model": "example/custom", "search_service": "off",
                                           "stt_service": "invalid", "workspace": str(tmp_path / "missing")}))
        assert "custom" in draft["reasoning"]["detail"]
        assert draft["stt"]["state"] == draft["shell"]["state"] == "fault"
        assert draft["search"]["state"] == "off"
        assert draft["search"]["target"] == "search_service"
        assert index(client.status(session=sid)) == default
        assert client.status() == reply
        with pytest.raises(ProtocolError):
            client.status(session=sid, draft={"network": "on"})
        with pytest.raises(ProtocolError):
            client.status(draft={"model": ["bad"]})
        with pytest.raises(ProtocolError):
            client.status(verify="true")
        with pytest.raises(ProtocolError):
            client.status(session="absent")


def test_dormant_mcp_uses_only_cached_facts_even_on_explicit_verify(paths, tmp_path, monkeypatch):
    marker = tmp_path / "started"
    args = ("-c", f"from pathlib import Path; Path({str(marker)!r}).touch()")
    for name, command in (("tools", sys.executable), ("absent", str(tmp_path / "missing"))):
        listed.add(listed.Entry(name=name, command=command, args=args), paths.home / "mcp_servers.toml")
    with running(paths) as (client, server):
        door = server.runtime.services["mcp_servers"].door
        with door.lock:
            door.servers["tools"].cached = True
        reply = client.status(draft={"search_service": "off"})
        assert index(reply)["mcp-tools"]["state"] == "live"
        assert index(reply)["mcp-absent"]["state"] == "off"
        assert str(marker) not in json.dumps(reply)
        monkeypatch.setattr(model_status, "handshakes", lambda *args: {})
        reply = client.status(verify=True)
        assert reply["verified"]
        assert index(reply)["mcp-absent"]["state"] == "fault"
        assert index(reply)["mcp-absent"]["target"] == "absent"
        assert door.thread is door.loop is None
        assert not marker.exists()


def test_verify_probes_each_active_source_once_without_returning_any_secret(paths, monkeypatch):
    from first_party import discover
    monkeypatch.setenv("OPENAI_API_KEY", "sensitive-test-value")
    discover("openai")
    seen = []

    def listing(request):
        seen.append(request["server"])
        return {"ok": True, "servers": [{"error": "sensitive-test-value"}]}

    draft = {"model": "openai/prism", "network": "on"}
    with running(paths) as (client, server):
        monkeypatch.setattr(server.runtime.services["models"], "models_message", listing)
        rows = index(client.status(draft=draft))
        for name in ("reasoning", "stt", "tts", "image", "search"):
            assert rows[name]["state"] == "live"
        assert not seen
        rows = index(client.status(draft=draft, verify=True))
        assert seen == ["openai"]
        assert "sensitive-test-value" not in json.dumps(rows)
        for name in ("reasoning", "stt", "tts", "image", "search"):
            assert rows[name]["state"] == "fault"
        assert rows["shell"]["state"] == "live"
        monkeypatch.setattr(InteractiveTerminal, "available", staticmethod(lambda **kwargs: False))
        assert index(client.status())["shell"]["state"] == "fault"
        assert index(client.status(draft={"network": "off"}))["search"]["target"] == "network"


def test_status_tracks_pairing_and_actual_caller_lifetimes_and_refuses_caller_reads(paths):
    with running(paths) as (client, server):
        web = Connection(paths, source="web", relayed=True)
        watch = web.watch_list()
        actor = {"kind": "caller", "id": "caller-1", "label": "Second client"}
        caller = Connection(paths, source="mcp", actor=actor)
        try:
            assert next(iter(watch))["sessions"] == []
            caller.hello()
            caller.hello()
            rows = index(client.status())
            paired = [row for row in rows.values() if row["page"] == "pairing"]
            assert sorted(row["name"] for row in paired) == ["Second client", "Workbench"]
            with pytest.raises(ProtocolError, match="user"):
                caller.status()
            with pytest.raises(ProtocolError, match="user"):
                caller.status(terminal=True)
            with pytest.raises(ProtocolError, match="user"):
                client.with_context(ceiling={"max_mode": "readOnly"}).status()
        finally:
            watch.close()
        deadline = time.monotonic() + 3
        while any(key.startswith("pair-") for key in index(client.status())):
            assert time.monotonic() < deadline
            time.sleep(.01)
    assert not server.connected.callers


def test_pin_is_reaped_on_exit_and_replaced_on_pid_reuse(paths, monkeypatch):
    from server import status
    from unittest.mock import Mock

    connections = status.Connections()
    targets = [Mock(), Mock()]
    for target in targets:
        target.wait_exited.return_value = False
    monkeypatch.setattr(status.process_identity, "pin", Mock(side_effect=targets))
    actor = Actor("caller", "one", "Tool")
    connections.observe(actor, 21)
    connections.observe(actor, 21)
    assert len(connections.callers) == 1
    targets[0].wait_exited.return_value = True
    connections.observe(actor, 21)
    targets[0].close.assert_called_once()
    assert len(connections.callers) == 1
    connections.close()
    targets[1].close.assert_called_once()


def test_early_status_requires_the_selected_lease_and_defers_recovery(paths, tmp_path, monkeypatch):
    from client.transport import passive_status
    from server import health
    from unittest.mock import Mock

    local(paths)
    with running(paths) as (client, server):
        root = str(health.ROOT)
        assert passive_status(root) == client.status()
        assert passive_status(str(tmp_path)) is None
        target = Mock()
        target.locked.return_value = nullcontext()
        target.current_version.return_value = health.ROOT.parent.name
        target.transaction = tmp_path / "journal"
        monkeypatch.setattr(health.install_folder, "installed", lambda: target)
        assert index(passive_status(root)) == index(client.status())
        target.checked.assert_called_once_with(health.ROOT.parent.name)
        target.transaction.touch()
        assert passive_status(root) is None
        target.transaction.unlink()
        target.current_version.return_value = "another"
        assert passive_status(root) is None
        target.current_version.return_value = health.ROOT.parent.name
        target.checked.side_effect = health.install_folder.InstallError("changed")
        assert passive_status(root) is None
    assert passive_status(root) is None


def test_native_reader_reports_the_same_live_status_and_defers_on_a_mismatch(paths, tmp_path):
    from helpers import server_process
    from operating_system import build
    from protocol import version
    from server import health

    build.launcher(health.ROOT, tmp_path, version.PROTOCOL)
    command = tmp_path / "bin/status"

    def read(*options, engine=health.ROOT):
        return subprocess.run([command, engine, "status", *options], capture_output=True,
                              encoding="utf-8", timeout=4)

    local(paths)
    # Launched below the server process, even this reader is a tool child.
    with running(paths):
        refused = read()
        assert refused.returncode != 0 and not refused.stdout
    with server_process(paths, tmp_path, [], use_config=True):
        client = Connection(paths, source="cli")
        actor = {"kind": "caller", "id": "editor", "label": 'Writer "Élodie" \\ Studio'}
        Connection(paths, source="mcp", actor=actor).hello()
        table, raw = read(), read("--json")
        assert table.returncode == raw.returncode == 0
        assert table.stdout == client.status(terminal=True)["terminal"]
        assert actor["label"] in table.stdout
        assert json.loads(raw.stdout) == client.status()
        for refused in (read(engine=tmp_path), read("--verify")):
            assert refused.returncode != 0 and not refused.stdout
    assert read().returncode != 0


def test_cli_verify_json_and_jump_share_the_engine_view(paths, tmp_path, monkeypatch, capsys):
    from apps.cli import main

    local(paths)
    opened = []
    monkeypatch.setattr(main, "run_tui", lambda args: opened.append(args) or 0)
    monkeypatch.setattr(main, "ensure_server", lambda *a, **k: None)
    monkeypatch.setattr(model_status, "handshakes", lambda service, checks: {"example": True})
    with running(paths) as (client, _):
        table = client.status(terminal=True)
        assert table.keys() == {"ok", "terminal"}
        assert table["terminal"].startswith("CORE\n")
        for row in index(client.status()).values():
            assert row["detail"] in table["terminal"] and "[" + row["id"] + "]" in table["terminal"]
        assert main.main(["status"]) == 0
        assert capsys.readouterr().out == table["terminal"]
        with pytest.raises(ProtocolError, match="terminal"):
            client.status(terminal="yes")
        session = client.start("Pick", workspace=str(tmp_path))["session"]
        assert main.main(["status", "--session", session, "--verify", "--json"]) == 0
        report = json.loads(capsys.readouterr().out)
        assert report["verified"] and index(report) == index(client.status(session=session))
        assert main.main(["status", "--open", "reasoning", "--session", session]) == 0
        assert opened == [["--status", "reasoning", "--session", session]]
        with pytest.raises(SystemExit) as caught:
            main.main(["status", "--open", "nonexistent"])
        assert caught.value.code == 2


def test_caller_overflow_and_description_clipping_are_visible(paths, monkeypatch):
    from server import status
    from unittest.mock import Mock

    connections = status.Connections()
    alive = set(range(1, 130))

    def pin(pid):
        target = Mock()
        target.wait_exited.side_effect = lambda timeout: pid not in alive
        return target

    monkeypatch.setattr(status.process_identity, "pin", pin)
    for pid in range(1, 130):
        connections.observe(Actor("caller", str(pid), "a" * 140), pid)
    view = status.View(build_runtime(paths), {})
    connections.add_to(view)
    assert len(view.appended) == 129 and len(connections.callers) == 128
    assert view.appended[0]["name"] == "a" * 119 + "…"
    assert view.appended[-1]["id"] == "caller-limit"
    view.add("long", "Server", "x" * 150, "mcp", "y" * 150)
    assert view.extensions[0]["detail"].endswith("…")
    assert view.extensions[0]["target"] == "y" * 150
    alive.intersection_update({129})
    view.appended.clear()
    connections.add_to(view)
    assert connections.overflow
    assert not connections.callers
    assert [row["id"] for row in view.appended] == ["caller-limit"]
    connections.close()
    assert not connections.overflow


def test_status_fast_path_requires_complete_rows_and_handles_short_writes(tmp_path):
    from server import health

    folder = health.ROOT / "operating_system"
    windows = (folder / "windows/status.h").read_text()
    printer = windows[windows.index("static void status_print"):windows.index('#include "../status.h"')]
    program = tmp_path / "check"
    source = r"""
#include <stdio.h>
#include <stdlib.h>
#include <wchar.h>
#define ZERO_PROTOCOL 1
#define HANDLE int
#define DWORD unsigned int
#define GetStdHandle(x) 1
#define GetConsoleMode(x,y) console
#define IS_HIGH_SURROGATE(c) ((c)==0xd800)
#define MultiByteToWideChar(a,b,c,d,e,f) widen(c,d,e)
static int console;
static int widen(const char *in, int n, wchar_t *w) {
    for(int i=0;i<n;i++) w[i]=in[i];
    w[4095]=0xd800;
    return n;
}
static int WriteConsoleW(int h, wchar_t *w, unsigned int n, DWORD *written, void *unused) {
    if (n>4096 || w[n-1]==0xd800) return 0;
    *written = n>1000 ? 1000 : n;
    for(unsigned int i=0;i<*written;i++) putchar(w[i]==0xd800?'a':w[i]);
    return 1;
}
static int WriteFile(int h,const char *p,int n,DWORD *written,void *unused) {
    *written=fwrite(p,1,n>500?500:n,stdout);
    return 1;
}
static int status_exchange(const char *p, int n, char *reply, int limit) {
    return fread(reply,1,limit,stdin);
}
""" + printer + r"""
#include "status.h"
int main(int argc, char **argv) {
    console=argc>1;
    return !active_status("/engine",1);
}
"""
    subprocess.run(["cc", "-x", "c", "-I", folder, "-", "-o", program],
                   input=source, text=True, check=True)
    def read(report, *args):
        payload = json.dumps(report) + "\n"
        result = subprocess.run([program, *args], input=payload, text=True, capture_output=True)
        return result.returncode, result.stdout, payload

    def row(key):
        return dict(id=key, name="a" * 5000, detail="test", state="live", page="general", target="")

    valid = dict(ok=True, core=[row("reasoning"), row("shell")],
                 extensions=[row(key) for key in (
                     "search", "stt", "tts", "image", "video", "browser", "desktop",
                 )], verified=False)
    for args in ([], ["console"]):
        code, printed, payload = read(valid, *args)
        assert code == 0 and printed == payload
    appended = valid["extensions"] + [row("mcp-remote"), row("caller-2"), row("pair-3")]
    assert read(dict(valid, extensions=appended))[0] == 0
    for bad in (dict(ok=True, core=[], verified=False), dict(valid, core=[]),
                dict(valid, core=[dict(row("reasoning"), page="retired"), row("shell")]),
                dict(valid, extensions=[row("search")] * 7),
                dict(valid, extensions=appended + [row("caller-2")]),
                dict(valid, extensions=appended + [row("new-id")]),
                dict(valid, extensions=valid["extensions"][:-1]),
                dict(valid, extensions=[{}] * 7), dict(valid, verified=True)):
        assert read(bad)[:2] == (1, "")


def test_verify_distinguishes_saved_auto_from_environment_chat(paths, monkeypatch):
    from credential_fixtures import seed_model_key

    from first_party import discover
    seed_model_key("openai", "saved-utility-test-value")
    discover("openai")
    monkeypatch.setenv("OPENAI_API_KEY", "chat-test-value")
    discover("openai")
    probes = []

    def listing(url, key, api, *, documents):
        probes.append(key)
        if key == "saved-utility-test-value":
            raise OSError("saved key rejected")
        return [{"id": "prism", "context_window": 80000}]

    monkeypatch.setattr(model_status.directory, "rows", listing)
    draft = {"model": "openai/prism", "network": "on"}
    with running(paths) as (client, server):
        rows = index(client.status(draft=draft, verify=True))
        assert rows["reasoning"]["state"] == "live"
        assert rows["tts"]["state"] == "fault"
        assert rows["stt"]["state"] == "fault"
        assert sorted(probes) == ["chat-test-value", "saved-utility-test-value"]
        assert "test-value" not in json.dumps(rows)


@pytest.mark.parametrize("manual", [True, False])
def test_first_verify_discovers_cold_environment_reasoning_and_all_utilities(paths, monkeypatch, manual):
    monkeypatch.setenv("GEMINI_API_KEY", "environment-fixture")
    if manual:
        (paths.home / "models.toml").write_text("[google]\ncontext_window = 4000\n", encoding="utf-8")
    seen = []
    def listing(url, key, api, *, documents):
        seen.append(key)
        return [{"id": "chat", "context_window": 8000, "utilities": ["search"]},
                *({"id": role, "utilities": [role]} for role in ("stt", "tts", "image", "video"))]

    monkeypatch.setattr(model_status.directory, "rows", listing)
    draft = {"model": "google/chat", "network": "on"}
    with running(paths) as (client, server):
        verified = index(client.status(draft=draft, verify=True))
        passive = index(client.status(draft=draft))
        for name in ("reasoning", *model_status.TITLES):
            assert verified[name] == passive[name]
            assert verified[name]["state"] == "live"
        assert seen == ["environment-fixture"]


def test_first_verify_reports_the_next_auto_recipient_even_on_withdrawal(paths, monkeypatch):
    from credential_fixtures import seed_model_key

    seed_model_key("google", "saved-fixture")
    monkeypatch.setenv("OPENAI_API_KEY", "environment-fixture")
    primary = [{"id": "chat", "context_window": 64000}]
    def listing(url, key, api, *, documents):
        if key == "saved-fixture":
            return [{"id": "draw", "utilities": ["image"]}]
        return list(primary)

    monkeypatch.setattr(model_status.directory, "rows", listing)
    draft = {"model": "openai/chat", "network": "on"}
    with running(paths) as (client, server):
        for expected in ("Google Gemini", "OpenAI", "Google Gemini"):
            verified = index(client.status(draft=draft, verify=True))
            passive = index(client.status(draft=draft))
            for name in ("reasoning", "image", "tts"):
                assert verified[name] == passive[name]
            assert expected in verified["image"]["detail"]
            assert verified["reasoning"]["state"] == ("live" if primary else "fault")
            assert verified["tts"]["state"] == ("live" if len(primary) > 1 else "off")
            if len(primary) == 1:
                primary.extend([{"id": "paint", "utilities": ["image"]}, {"id": "voice", "utilities": ["tts"]}])
            else:
                primary.clear()


def test_passive_ollama_status_never_negotiates_a_version(paths, monkeypatch):
    url = servers.catalog()["ollama"]["url"]
    directory = model_status.directory
    directory.listing(url, servers.NO_KEY, server="ollama",
                      fetch=lambda docs: [{"id": "chat", "context_window": 8000}])
    probes = []
    def delayed(url):
        probes.append(url)
        time.sleep(0.08)
    monkeypatch.setattr(directory, "server_version", delayed)
    started = time.monotonic()
    assert model_status.reasoning("chat", {"ollama": {"chat": 8000}})[2]
    assert time.monotonic() - started < 0.030
    assert probes == []
