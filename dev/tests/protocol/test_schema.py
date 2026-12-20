"""The one door's published shape: protocol/schema.json, written from
protocol/messages.py, is a valid JSON Schema, matches the messages, and takes
every request ZERO's own client sends."""

import json
import re

import jsonschema
import pytest

from client import connection as wire
from client.connection import Connection
from protocol import messages, schema, version


def test_schema_json_is_written_from_the_messages():
    # After a change to a message: python -m protocol.schema (in ZERO's folder)
    assert schema.PATH.read_text() == schema.text()


def test_the_schema_is_valid_json_schema_and_names_the_protocol():
    published = json.loads(schema.PATH.read_text())
    jsonschema.Draft202012Validator.check_schema(published)
    assert published["x-protocol"] == version.PROTOCOL
    assert len(published["oneOf"]) == len(messages.MESSAGES)


def test_every_message_is_named_noun_slash_verb_in_lowercase():
    for name in messages.MESSAGES:
        assert re.fullmatch(r"[a-z]+(/[a-z]+(_[a-z]+)*)+", name), name


def test_what_a_message_requires_is_among_its_fields():
    for name, spec in messages.MESSAGES.items():
        assert set(spec["required"]) <= set(spec["fields"]), name


def test_request_refuses_a_message_or_a_field_the_protocol_lacks():
    with pytest.raises(ValueError, match="no message"):
        messages.request("session/dance")
    with pytest.raises(ValueError, match="takes no"):
        messages.request("session/stop", colour="red")
    # A field called name is a field, not the message's name
    assert messages.request("model/server/disconnect", name="x") == {
        "message": "model/server/disconnect", "name": "x",
    }


def sent_by_the_client(monkeypatch, paths):
    """Every payload ZERO's Connection sends, one call of each method."""
    sent = []

    def fake_request(path, payload, timeout=30):
        sent.append(payload)
        return {"ok": True, "admitted": True, "session": "s", "url": "u",
                "models": [], "grants": [], "sessions": [], "records": [],
                "earlier_count": 0, "jobs": [], "settings": [], "error": None,
                "trash": "t", "projects": [],
                "project": {"project_id": "proj_1", "name": "Demo", "root": "/tmp", "created_at": 1.0},
                "removed": "proj_1", "project_id": "proj_1",
                "timed_out": False, "ready": [], "cleaned": True,
                "path": "/tmp/wt", "branch": "zero/s", "branch_kept": False,
                "commits_ahead": 0}

    monkeypatch.setattr(wire, "request", fake_request)
    c = Connection(paths, source="test")
    c.hello()
    c.start("Idle", mode="workspace", network="on", project_id="proj_1")
    c.start("Defaults")
    c.send("hi", workspace="/w", choice="yes", project_id="proj_1")
    c.send("more", session="s", when_busy="queue", reply_to="a1", network="off")
    c.send("attached", mode="readOnly", attachments=["att_1"], network="on")
    c.continue_session("s")
    c.stop("s")
    c.cleanup_worktree("s", keep_branch=True, force=True, expected_seq=2)
    c.wait_sessions([{"session_id": "s", "after_seq": 0}], wait_for="turn_settled", timeout_seconds=5)
    c.sessions(archived=None, workspace="/w", project_id="proj_1", state="idle", limit=10)
    c.fork("s", fork_seq=2)
    c.projects()
    c.add_project("/tmp", name="Demo")
    c.rename_project("proj_1", "Renamed")
    c.remove_project("proj_1")
    c.set_session_project("s", "proj_1")
    c.set_session_project("s", None)
    c.history("s", after=3, limit=None)
    c.mark_seen("s", 4)
    c.rename("s", "A title")
    c.archive("s")
    c.archive("s", archived=False)
    c.archive("s", branch=True)
    c.archive("s", archived=False, branch=True)
    c.delete("s")
    c.set("s", mode="readOnly", thinking_effort="high")
    c.set("s", network="off")
    c.jobs()
    c.jobs("s")
    c.grants("s")
    c.forget_grant("s", "g1")
    c.models()
    c.servers()
    c.credentials_status()
    c.credentials_list(owner="model", query="example", offset=1, limit=5)
    c.credentials_answer("s", "ask", values={"api_key": "fixture"})
    c.credentials_answer("s", "ask", cancel=True)
    c.login_start("fixture", device_name="Workstation")
    c.login_status("login", name="fixture")
    c.login_cancel("login", name="fixture")
    c.login_complete("fixture", "login", "http://127.0.0.1:1457/auth/callback?code=fixture")
    c.account_list()
    c.account_use("fixture", "registration")
    c.logout("fixture", registration_id="registration", force_local=True)
    c.probe(name="deepseek")
    c.connect("mine", "small", url="http://x/v1", key="", context_window=8192)
    c.disconnect("mine")
    c.settings()
    c.status()
    c.status(draft={"network": "on", "stt_service": "auto", "search_service": "off"})
    c.status(session="test-session", verify=True)
    c.set_setting("max_jobs", 80)
    c.mcp_add(
        "rea", command="rea", args=["mcp"], idle_seconds=120, stateful=True,
    )
    c.mcp_add(
        "docs", url="https://docs.example.test/sse", transport="sse",
        auth="oauth", oauth_scopes=["read"], oauth_client_id="cid",
    )
    c.mcp_login_start("docs", device_name="Workstation")
    c.mcp_login_status("docs", "login-1")
    c.mcp_login_cancel("docs", "login-1")
    c.mcp_login_complete("docs", "login-1", "http://127.0.0.1:1457/auth/callback?code=ok")
    c.mcp_logout("docs", registration_id="reg-1", force_local=True)
    c.mcp_secret_set("docs", "TOKEN", "fixture-secret")
    return sent


def test_every_request_the_client_sends_fits_the_schema(monkeypatch, paths):
    published = json.loads(schema.PATH.read_text())
    validator = jsonschema.Draft202012Validator(published)
    sent = sent_by_the_client(monkeypatch, paths)
    for payload in sent:
        errors = [e.message for e in validator.iter_errors(payload)]
        assert errors == [], payload
    for name, expected in (("session/start", ["on", None]),
                           ("session/send", [None]),
                           ("session/submit", ["off"]),
                           ("session/send_with_attachments", ["on"]),
                           ("session/set", [None, "off"])):
        assert [payload.get("network") for payload in sent if payload["message"] == name] == expected
    assert all(payload.get("network", "") is not None for payload in sent)
    # The streams' requests too
    for payload in (
        messages.request("session/watch", session="s", after=0),
        messages.request("session/list", watch=True),
    ):
        assert not validator.is_valid(payload)
        assert validator.is_valid(wire.whole(payload))


def test_a_request_with_a_field_too_many_or_a_wrong_type_does_not_fit():
    validator = jsonschema.Draft202012Validator(
        json.loads(schema.PATH.read_text())
    )
    assert not validator.is_valid({"protocol": version.PROTOCOL, "message": "session/stop", "id": "1",
                                   "session": "s", "source": "x", "extra": 1})
    assert not validator.is_valid({"protocol": version.PROTOCOL, "message": "session/mark_seen", "session": "s",
                                   "seq": "four"})


def test_a_commands_fields_in_the_protocol_are_its_tools_declared_output():
    # The registry as the assembly fills it (conftest imports it)
    from core import tools
    declared = {name: spec["type"] for name, spec in
                tools.TOOLS["run_command"]["output_schema"]["properties"].items()}
    published = {name: spec["type"] for name, spec in
                 messages.COMMAND_FIELDS.items()}
    assert published == declared


def keys_read(function):
    """The string keys a function reads: `x["key"]` and `x.get("key")`."""
    import ast
    import inspect
    import textwrap
    tree = ast.parse(textwrap.dedent(inspect.getsource(function)))
    for node in ast.walk(tree):
        if isinstance(node, ast.Subscript) and isinstance(
                node.slice, ast.Constant) and isinstance(node.slice.value, str):
            yield node.slice.value
        elif (isinstance(node, ast.Call)
                and getattr(node.func, "attr", "") == "get" and node.args
                and isinstance(node.args[0], ast.Constant)):
            yield node.args[0].value


def test_what_the_client_reads_of_a_tool_record_is_in_the_protocol():
    from client import render
    from core import entries

    spec = entries.SPECS["tools/result"]
    declared = {*spec.public_fields, *messages.COMMAND_FIELDS}
    assert set(keys_read(render.outcome_of)) <= declared
    # And the schema publishes it
    published = json.loads(schema.PATH.read_text())
    assert published["$defs"]["command_fields"]["properties"] == messages.COMMAND_FIELDS


def test_single_protocol_and_error_codes():
    published = json.loads(schema.PATH.read_text())
    assert published["x-protocol"] == version.OLDEST == version.PROTOCOL == 15
    assert published["$defs"]["error"]["properties"]["code"] == {
        "enum": [messages.AUTHORIZATION_REFUSED, messages.REQUIRES_USER, "seq_advanced"],
    }
