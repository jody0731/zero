"""Permission settings through admission, persisted turns and protocol projection."""

import json
import os
import threading
import tomllib

import jsonschema
import pytest

import assembly
import settings
from apps.tui import config as tui_config
from client.connection import Watch, request
from core import entries, timeline
from dev.evalkit.scripted import ScriptedModel
from helpers import in_process_server
from protocol import schema, version
from server.admission import Message
from server.main import build_runtime
from server.rebuild import adopted_row
from server.server import Server
from server.services import Principal
from sessions.log import Log
from test_runtime import send
from test_subagents import bind_commissioner, start as start_subagent


@pytest.mark.parametrize("retired", settings.RETIRED_MODES)
def test_retired_mode_refuses_before_config_or_state_changes(paths, retired):
    config_path = paths.home / "config.toml"
    config_path.write_text(f'''mode = "{retired}"
model = "scripted"
thinking_effort = "xhigh"
network = "on"
server_idle_minutes = 18
judge_model = "retired"
future_setting = "keep"

[tui]
theme = "custom"
''')
    original = config_path.read_bytes()
    with pytest.raises(ValueError, match="zero update --home"):
        build_runtime(paths, mcp_servers=None)
    assert config_path.read_bytes() == original
    assert not paths.state.exists()


@pytest.mark.parametrize("tui", [
    'tui = { keys = { send = "ctrl+s" } }\n',
    'tui.keys.send = "ctrl+s"\n',
    '[tui.keys]\nsend = "ctrl+s"\n',
    'tui.keys.send = "ctrl+s"\n[tui.future]\ncolors = ["red", "blue"]\n',
])
def test_mode_changes_preserve_toml_bindings_across_saves(paths, tui):
    path = paths.home / "config.toml"
    path.write_text(
        'mode = "full"\njudge_model = "old"\njudge_retries = 2\n'
        'future_value = """\n[part of a string]\nunchanged\n"""\n' + tui,
    )
    original = tomllib.loads(path.read_text())
    bindings = tui_config.load(path)["keys"]
    assert bindings == {"send": "ctrl+s"}
    runtime = build_runtime(paths, config=settings.Config(path), mcp_servers=None)
    try:
        zero = Server(runtime, paths)
        for name, value in (("mode", "readOnly"), ("server_idle_minutes", 19)):
            assert zero.answer({"message": "setting/set", "name": name, "value": value})["ok"]
            saved = tomllib.loads(path.read_text())
            assert saved["tui"] == original["tui"]
            assert saved["future_value"] == original["future_value"]
            assert tui_config.load(path)["keys"] == bindings
            assert saved["mode"] == "readOnly"
            assert not any(key.startswith("judge_") for key in saved)
    finally:
        runtime.stop()
        runtime.store.close()


def test_default_modes_and_networks_in_session_build(tmp_path):
    for unattended, options, expected in (
        (False, {}, ("workspace", "on")),
        (True, {}, ("workspace", "on")),
        (True, {"mode": "workspace", "network": "off"}, ("workspace", "off")),
        (True, {"mode": "full"}, ("full", "on")),
    ):
        session = assembly.make_session("scripted", tmp_path / "logs", workspace=tmp_path,
                                        client=ScriptedModel([]), unattended=unattended, **options)
        assert (session.tool_context["mode"], session.settings["network"]) == expected


def test_fresh_unattended_admission_records_its_mode_and_network(paths, make_runtime):
    model = ScriptedModel([{"content": "Ready."}])
    runtime = make_runtime({"New work": model})
    runtime.services["mcp_servers"].door = None
    try:
        sid = runtime.admit(Message("unattended", "New work", source="zero", unattended=True))["session"]
        row = runtime.store.session(sid)
        assert (row["mode"], row["network"], row["started_by"]) == ("workspace", "on", "zero")
        runtime.start()
        assert runtime.wait(timeout=3) and model.done
        saved = runtime.read_branch(sid)[0].entry.get("settings")
        assert (saved["mode"], saved["network"]) == ("workspace", "on")
    finally:
        runtime.stop()
        runtime.store.close()


def test_unconverted_modes_block_turns_and_replay(paths, make_runtime, tmp_path):
    model = ScriptedModel([{"content": "This turn should never run."}])
    runtime = make_runtime({"Original": model})
    try:
        sid = Server(runtime, paths).answer({"message": "session/start", "source": "cli", "title": "Original",
                                             "workspace": str(tmp_path), "mode": "workspace"})["session"]
        path = paths.sessions / f"{sid}.jsonl"
        log = Log(path)
        log.append("session", model="scripted", mode="workspace", settings={"network": "on"})
        log.append("switch", **{"from": {"mode": "auto+"}, "to": {"mode": "workspace"}})
        original = path.read_bytes()
        zero = Server(runtime, paths)
        refused = zero.answered({"message": "session/submit", "id": "new", "session": sid,
                                 "text": "Resume", "source": "cli"}, version.PROTOCOL)
        assert not refused["ok"] and "zero update --home" in refused["error"]
        with pytest.raises(timeline.OldLog):
            runtime.history(sid)
        assert not model.calls and path.read_bytes() == original
    finally:
        runtime.stop()
        runtime.store.close()


def test_database_rebuild_restores_switches_and_a_forks_pending_permissions(paths, make_runtime):
    model = ScriptedModel([{"content": "First."}, {"content": "Second."}])
    runtime = make_runtime({"Work": model})
    runtime.services["mcp_servers"].door = None
    try:
        sid = send(runtime, "Work", mode="workspace", network="off")["session"]
        runtime.start()
        assert runtime.wait(timeout=3)
        first = next(record.seq for record in runtime.log(sid).branch()
                     if entries.has(record.entry, "user_message"))
        runtime.set_session(sid, mode="full", network="on")
        send(runtime, "Switch", session=sid)
        assert runtime.wait(timeout=3)
        child = runtime.fork(sid, seq=first)["session"]["id"]
        assert runtime.runs_with(child)["network"] == "on"
    finally:
        runtime.stop()
        runtime.store.close()
    paths.db.unlink()
    reopened = build_runtime(paths, model="scripted", mcp_servers=None)
    try:
        reopened.start()
        assert [(reopened.runs_with(id)["mode"], reopened.runs_with(id)["network"])
                for id in (sid, child)] == [("full", "on"), ("full", "on")]
    finally:
        reopened.stop()
        reopened.store.close()


def test_subagents_inherit_the_permission_pair_of_the_commissioning_turn(paths, make_runtime):
    entered = threading.Event()
    release = threading.Event()

    class Parent(ScriptedModel):
        def create(self, *args, **kwargs):
            if len(self.calls) == 1:
                entered.set()
                assert release.wait(3)
            return super().create(*args, **kwargs)

    parent = Parent([
        {"content": "First turn."},
        start_subagent(title="Fresh"),
        start_subagent(title="Fork", context={"fork_from": "COMMISSIONER"}),
        {"content": "Commissioned."},
        {"content": "Next turn."},
    ])
    children = {name: ScriptedModel([{"content": "Child finished."}])
                for name in ("Fresh", "Fork")}
    runtime = make_runtime({"Parent": parent, **children})
    runtime.services["mcp_servers"].door = None
    try:
        sid = send(runtime, "Parent", mode="workspace", network="off")["session"]
        runtime.start()
        assert runtime.wait(timeout=3)
        bind_commissioner(parent, sid)
        send(runtime, "Commission the helpers", session=sid)
        assert entered.wait(3)
        zero = Server(runtime, paths)
        switch = zero.answer({"message": "session/set", "session": sid, "network": "on"})
        assert switch["ok"] and switch["next_turn"]
        assert runtime.store.session(sid)["network"] == "on"
        assert runtime.log(sid).running_with()["network"] == "off"
        release.set()
        assert runtime.wait(timeout=3)

        rows = runtime.services["subagents"].store.children(sid)
        assert len(rows) == 2 and all(model.done for model in children.values())
        for commissioned in rows:
            child = commissioned["session"]
            records = runtime.read_branch(child)
            header = records[0]
            copied_through = (header.entry.get("forked_from") or {}).get("seq", 1)
            header_row = adopted_row(child, [r for r in records if r.seq <= copied_through], str)
            for saved in (runtime.store.session(child), header_row,
                          timeline.running_with(records), runtime.live[child].settings):
                assert (saved["mode"], saved["network"]) == ("workspace", "off")
        send(runtime, "Parent next turn", session=sid)
        assert runtime.wait(timeout=3) and parent.done
        assert runtime.log(sid).running_with()["network"] == "on"
    finally:
        release.set()
        runtime.stop()
        runtime.store.close()


def test_rebuild_keeps_only_an_unconsumed_fork_header_switch(paths, make_runtime):
    model = ScriptedModel([{"content": "Copied turn."}, {"content": "Fork turn."}])
    runtime = make_runtime({"Parent": model})
    runtime.services["mcp_servers"].door = None
    try:
        sid = send(runtime, "Parent", mode="workspace", network="off")["session"]
        runtime.start()
        assert runtime.wait(timeout=3)
        runtime.set_session(sid, network="on")
        unstarted, settled = (runtime.fork(sid)["session"]["id"] for _ in range(2))
        for child in (unstarted, settled):
            header = runtime.read_branch(child)[0].entry
            assert header.get("settings")["network"] == "off"
            assert header.get("row")["switch"]["network"] == "on"
        runtime.set_session(settled, network="off")
        send(runtime, "Start the fork", session=settled)
        assert runtime.wait(timeout=3) and model.done
        records = runtime.read_branch(settled)
        cutoff = records[0].entry.get("forked_from")["seq"]
        settlement, = [record.entry for record in records
                       if record.seq > cutoff and timeline.is_switch(record)]
        assert settlement.get("from") == settlement.get("to") == {}
        assert runtime.store.session(settled)["switch"] is None
    finally:
        runtime.stop()
        runtime.store.close()
    paths.db.unlink()

    reopened = build_runtime(paths, model="scripted", mcp_servers=None)
    try:
        reopened.start()
        unstarted_row = reopened.store.session(unstarted)
        settled_row = reopened.store.session(settled)
        assert unstarted_row["network"] == "on"
        assert json.loads(unstarted_row["switch"]) == {"network": "on"}
        assert settled_row["network"] == "off" and settled_row["switch"] is None
    finally:
        reopened.stop()
        reopened.store.close()


@pytest.fixture
def permission_server(paths, monkeypatch):
    with in_process_server(paths, [{"content": "Ready."}, {"content": "Switched."}],
                           monkeypatch) as server:
        yield server


@pytest.mark.parametrize("wire", range(version.OLDEST, version.PROTOCOL + 1))
def test_serialized_permissions_replies_and_watches_fit_the_wire_schema(permission_server, paths, wire):
    published = json.loads(schema.PATH.read_text())
    assert published["x-protocol"] == wire
    strict = schema.strict(published)

    def validate(message, reply, kind="reply"):
        definition = f"{schema.key(message)}.{kind}" if reply.get("ok") is not False else "error"
        assert definition in strict["$defs"]
        jsonschema.Draft202012Validator(
            {"$defs": strict["$defs"], "$ref": f"#/$defs/{definition}"},
        ).validate(reply)
        return reply

    def call(message, **fields):
        reply = request(paths.socket, {"message": message, "protocol": wire, **fields}, 3)
        return validate(message, reply)

    denied = call("server/authorize", relayed_for_pid=os.getpid())
    assert not denied["ok"]
    assert denied["code"] == "authorization_refused"
    runtime = permission_server.runtime
    sid = send(runtime, "Work", mode="workspace", network="off")["session"]
    assert runtime.wait(timeout=3)
    for name in ("server/hello", "setting/list", "session/list"):
        assert call(name)["ok"]
    assert call("session/set", id="set", session=sid, mode="workspace", network="on",
                thinking_effort="default")["ok"]
    send(runtime, "Switch", session=sid)
    assert runtime.wait(timeout=3)
    assert call("session/read", session=sid)["ok"]
    refused = request(paths.socket, {"message": "session/read", "protocol": wire - 1, "session": sid}, 3)
    assert not refused["ok"] and "records" not in refused
    assert "protocols 15 to 15" in refused["error"]
    assert call("session/fork", id="fork", session=sid, source="cli")["ok"]

    with Watch(paths.socket, payload={"message": "session/watch", "protocol": wire,
                                      "session": sid}) as watch:
        watch.conn.settimeout(2)
        for event in watch:
            validate("session/watch", event, "event")
            fields = event.get("record", {}).get("entry", {}).get("fields", {})
            if fields.get("kind") == "switch":
                assert fields["to"]["network"] == "on"
                break
        else:
            pytest.fail("no session switch event")
    with Watch(paths.socket, payload={"message": "session/list", "protocol": wire,
                                      "watch": True}) as watch:
        watch.conn.settimeout(2)
        stream = iter(watch)
        assert validate("session/list", next(stream), "event")["sessions"]
        assert call("session/rename", id="rename", session=sid, title="Renamed")["ok"]
        assert validate("session/list", next(stream), "event")["upsert"]


def test_older_submit_cannot_consume_a_request_id_or_change_the_network(paths):
    principal = Principal(relayed=False)
    runtime = build_runtime(paths, model="scripted", mcp_servers=None)
    zero = Server(runtime, paths)
    request = {"id": "prior", "message": "session/submit", "mode": "workspace", "source": "cli", "text": "Work"}
    try:
        refused = zero.reply_to("session/submit", request, 10, principal=principal)
        assert not refused["ok"] and "protocols 15 to 15" in refused["error"]
        assert not runtime.store.session_ids()
        created = zero.reply_to("session/submit", request, version.PROTOCOL, principal=principal)
        assert created["admitted"]
        retried = zero.reply_to("session/submit", request, version.PROTOCOL, principal=principal)
        assert retried["ok"] and not retried["admitted"] and retried["session"] == created["session"]
        conflict = zero.reply_to("session/submit", {**request, "network": "on"},
                                 version.PROTOCOL, principal=principal)
        assert not conflict["ok"]
    finally:
        runtime.stop()
        runtime.store.close()
