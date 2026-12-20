"""Wave 1 foundations: component manifests, pure-data protocol loading,
switchable/aliased/validated settings, Runtime.run_on_session & Service hooks,
and HTTP door component web UI discovery."""

import copy
import json
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

import settings
from apps.http_door.door import Door, SECURITY_HEADERS, discover_web_ui
from core import components, timeline
from protocol import commands, messages
from server.runtime import Message, Refused
from server.services import Service
from dev.evalkit.scripted import ScriptedModel


def test_component_manifest_and_build_carriers_are_clean_and_frozen():
    manifest = components.ComponentManifest(name="sample", order=10)
    assert manifest.name == "sample"
    assert manifest.order == 10
    assert manifest.entries == ()
    assert manifest.settings == ()
    assert not hasattr(manifest, "system_sources")
    assert manifest.prepare_session is None
    assert manifest.session_hooks is None
    assert manifest.after_session is None
    assert manifest.service is None
    assert manifest.doctor is None
    with pytest.raises(AttributeError):
        manifest.name = "changed"
    session_build = components.SessionBuild(
        model="m", mode="workspace", network="on", runs_as="workspace", server=object(),
        resolved=object(), limits={}, log=None, workspace=Path("/tmp"), ask=None,
    )
    assert session_build.tool_context == {} and session_build.settings == {}
    service_build = components.ServiceBuild(config=lambda: {}, limits={})
    assert service_build.services == {}


def test_protocol_json_loader_merges_defs_rows_messages_extensions_and_commands(
    tmp_path,
):
    comp = tmp_path / "components" / "sample"
    comp.mkdir(parents=True)
    item_schema = {"type": "object", "properties": {"id": {"type": "string"}}}
    (comp / "protocol.json").write_text(json.dumps({
        "defs": {"sample_item": item_schema},
        "rows": {"sample": item_schema},
        "messages": {
            "sample/ping": {
                "about": "Ping sample.",
                "fields": {"name": {"type": "string"}},
                "required": ["name"],
                "reply": {"pong": {"type": "boolean"}},
                "changes": True,
                "timeout_seconds": 75,
                "stamp_source": True,
            },
        },
        "row_extensions": {
            "ask": {"kind": {"type": "string", "enum": ["custom_ask"]}},
            "session": {"sample_count": {"type": "integer"}},
        },
        "message_extensions": {
            "session/send": {
                "fields": {"sample_flag": {"type": "boolean"}},
            },
            "session/read": {
                "reply": {
                    "runs_with": {
                        "type": "object",
                        "properties": {"sample_setting": {"type": "string"}},
                    },
                },
            },
        },
        "commands": {"/sample": "run sample command"},
    }))
    # Stale top-level folders must not be loaded by the components/ scanner
    stale_dir = tmp_path / "dev"
    stale_dir.mkdir()
    (stale_dir / "protocol.json").write_text(json.dumps({
        "messages": {"dev/nope": {"about": "Must not load."}},
        "commands": {"/nope": "must not load"},
    }))

    defs = {}
    rows = copy.deepcopy(messages.ROWS)
    msgs = copy.deepcopy(messages.MESSAGES)
    messages.load_protocol_files(tmp_path, defs=defs, rows=rows, messages=msgs)

    assert "sample_item" in defs
    assert "sample" in rows
    assert "sample/ping" in msgs
    assert "dev/nope" not in msgs
    ping = msgs["sample/ping"]
    assert ping["timeout_seconds"] == 75
    assert ping["stamp_source"] is True
    assert ping["changes"] is True
    assert "id" in ping["fields"] and "id" in ping["required"]
    assert "custom_ask" in rows["ask"]["properties"]["kind"]["enum"]
    assert "permission" in rows["ask"]["properties"]["kind"]["enum"]
    assert rows["session"]["properties"]["sample_count"] == {"type": "integer"}
    assert "sample_flag" in msgs["session/send"]["fields"]
    # session/submit was deep-copied independently and stays unmutated here
    assert "sample_flag" not in msgs["session/submit"]["fields"]
    assert "sample_setting" in msgs["session/read"]["reply"]["runs_with"]["properties"]

    loaded_cmds = commands.load_commands(tmp_path, {"/new": "new", "/quit": "quit"})
    assert list(loaded_cmds) == ["/new", "/sample", "/quit"]
    assert "/nope" not in loaded_cmds


def test_settings_aliases_validate_and_listing_wire_hygiene(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "SETTINGS", list(settings.SETTINGS))
    monkeypatch.setattr(settings, "BY_NAME", dict(settings.BY_NAME))
    monkeypatch.setattr(settings, "DEFAULTS", dict(settings.DEFAULTS))
    monkeypatch.setattr(settings, "ALIASES", dict(settings.ALIASES))
    monkeypatch.setattr(settings, "SHOWN", list(settings.SHOWN))

    def only_lower(value):
        return None if value == value.lower() else "must be lowercase"

    extra = settings.Setting(
        "sample_label", "Default", "Sample label", "alpha", "string",
        aliases=("old_sample_label",), switchable=True, empty_means_none=True,
        validate=only_lower, model_visible=True,
    )
    settings.add(extra)

    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text('file_format = 1\nold_sample_label = "beta"\n')
    loaded = settings.load(cfg_path)
    assert loaded["sample_label"] == "beta"
    assert settings.unknown_settings(cfg_path.read_text()) == {}

    assert settings.check(extra, "UPPER") == "must be lowercase"
    assert settings.check(extra, "lower") is None

    cfg = settings.Config(cfg_path)
    listing = cfg.listing()
    serialized = json.dumps(listing)
    assert "sample_label" in serialized
    row = next(item for item in listing if item["name"] == "sample_label")
    assert set(row) == {*settings.WIRE_FIELDS, "value"}
    for hidden in ("aliases", "switchable", "empty_means_none", "validate",
                   "model_visible"):
        assert hidden not in row


def test_runtime_run_on_session_and_service_extensions(make_runtime, tmp_path):
    (tmp_path / "workspace").mkdir()
    runtime = make_runtime({"hi": ScriptedModel([{"content": "hello"}])})
    sid = runtime.admit(Message("m1", "hi", source="cli",
                                workspace=str(tmp_path / "workspace")))["session"]
    runtime.start()
    assert runtime.wait(timeout=10)

    # Precheck refusal runs before holding the runner.
    with pytest.raises(Refused, match="cannot run"):
        runtime.run_on_session(
            sid, "check", lambda session: None,
            precheck=lambda: (_ for _ in ()).throw(Refused("cannot run")),
        )
    assert sid not in runtime.runners

    # Idle run_on_session executes fn(session) on a runner thread and settles.
    ran = threading.Event()
    seen = []

    def work(session):
        seen.append(session.log.path.stem)
        ran.set()

    assert runtime.run_on_session(sid, "probe", work) is None
    assert ran.wait(timeout=5)
    assert runtime.wait(timeout=10)
    assert seen == [sid]

    # Busy handling calls if_busy or refuses by default.
    from helpers import turn_running

    with turn_running(runtime, sid):
        assert runtime.run_on_session(
            sid, "probe", lambda s: None,
            if_busy=lambda harness, row: {"queued": row["id"]},
        ) == {"queued": sid}
        with pytest.raises(Refused, match="busy"):
            runtime.run_on_session(sid, "probe", lambda s: None)

    class ExtraService(Service):
        name = "extra"
        private_ask_kinds = {"token_input": "Use the token form."}

    extra = ExtraService()
    extra.attach(runtime)
    runtime.services["extra"] = extra
    assert runtime.private_ask_kinds["token_input"] == "Use the token form."


def test_http_door_discovers_and_guards_component_web_ui_assets(paths, tmp_path):
    comp_ui = tmp_path / "components" / "demo" / "web_ui"
    comp_ui.mkdir(parents=True)
    (comp_ui / "ui.js").write_text("export function register(host) {}\n")
    (comp_ui / "style.css").write_text(".demo { color: red; }\n")
    (comp_ui / "icon.svg").write_text("<svg></svg>\n")
    (comp_ui / "blocked.mjs").write_text("export const bad = 1;\n")
    plain_ui = tmp_path / "components" / "plain" / "web_ui"
    plain_ui.mkdir(parents=True)
    (plain_ui / "ui.js").write_text("export function register(host) {}\n")
    (tmp_path / "secret.js").write_text("do not serve\n")
    (comp_ui / "escape.js").symlink_to(tmp_path / "secret.js")
    # Stale top-level folders must never be discovered
    dev_ui = tmp_path / "dev" / "web_ui"
    dev_ui.mkdir(parents=True)
    (dev_ui / "ui.js").write_text("export function register() {}\n")

    discovered = discover_web_ui(tmp_path)
    assert discovered == [
        {
            "name": "demo",
            "module": "/ui/components/demo/ui.js",
            "style": "/ui/components/demo/style.css",
        },
        {
            "name": "plain",
            "module": "/ui/components/plain/ui.js",
            "style": None,
        },
    ]

    door = Door(paths, port=0, ensure=lambda: None, components_root=tmp_path)
    thread = threading.Thread(target=door.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{door.port}"
    try:
        with urllib.request.urlopen(f"{base}/ui/components.json") as resp:
            assert resp.status == 200
            payload = json.loads(resp.read().decode())
            assert payload == discovered
            for header, expected in SECURITY_HEADERS:
                assert resp.headers[header] == expected

        for rel, ctype in (
            ("ui.js", "text/javascript; charset=utf-8"),
            ("style.css", "text/css; charset=utf-8"),
            ("icon.svg", "image/svg+xml"),
        ):
            with urllib.request.urlopen(f"{base}/ui/components/demo/{rel}") as resp:
                assert resp.status == 200
                assert resp.headers["Content-Type"] == ctype
                for header, expected in SECURITY_HEADERS:
                    assert resp.headers[header] == expected

        for bad_path in (
            "/ui/components/demo/blocked.mjs",
            "/ui/components/demo/escape.js",
            "/ui/components/demo/../secret.js",
            "/ui/components/dev/ui.js",
            "/ui/components/missing/ui.js",
        ):
            with pytest.raises(urllib.error.HTTPError) as err:
                urllib.request.urlopen(f"{base}{bad_path}")
            assert err.value.code == 404
    finally:
        door.shutdown()
        door.server_close()
        thread.join(timeout=5)
