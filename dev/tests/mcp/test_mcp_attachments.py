"""Agent effort selection and session attachment delivery through MCP."""

import threading

import pytest

import assembly
from client.connection import Connection
from client.timeline import Timeline
from client.zero_client import ZeroClient
from dev.evalkit.scripted import ScriptedModel
from server.main import build_runtime
from server.server import Server
from test_mcp import call


def test_effort_is_native_and_omission_differs_from_null(paths, tmp_path, monkeypatch):
    submitted = []
    client = ZeroClient(paths=paths, auto_start=False)
    monkeypatch.setattr(client.connection, "hello", lambda: {"model": "scripted"})
    monkeypatch.setattr(client.connection, "features", lambda *args, **kwargs: {})
    def reply(payload, **kwargs):
        submitted.append(payload)
        return {"ok": True, "receipt": {"agent_id": "worker"}}
    monkeypatch.setattr(client.connection, "reply_to", reply)
    args = {"message": "Read the sample", "workspace": str(tmp_path), "wait_seconds": 0}
    for effort in ("xhigh", "default"):
        error, receipt = call(client, "start_agent", {**args, "effort": effort})
        assert not error and receipt["agent_id"] == "worker"
        assert submitted[-1]["workspace"] == str(tmp_path)
        assert submitted[-1]["effort"] == effort
    assert not call(client, "start_agent", args)[0]
    assert "effort" not in submitted[-1]
    assert call(client, "start_agent", {**args, "effort": None})[0]
    assert len(submitted) == 3


@pytest.fixture
def mcp_server(paths, tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    artifact = work / "out.txt"
    artifact.write_text("artifact output\n")

    models = {}

    def make_session(sid, info, log=None, ask=None):
        kwargs = {} if ask is None else {"ask": ask}
        client = models.get(info["title"]) or models["default"]
        return assembly.server_session(
            paths, sid, info, log=log, client=client,
            instructions=None, workspace=work,
            workspace_writes=True, **kwargs,
        )

    runtime = build_runtime(paths, make_session, model="scripted")
    svc = Server(runtime, paths)
    svc.models = models
    ready = threading.Event()
    thread = threading.Thread(
        target=svc.serve, kwargs={"ready": ready}, daemon=True,
    )
    thread.start()
    assert ready.wait(10)
    try:
        yield svc, Connection(paths, source="mcp-test"), work, artifact
    finally:
        svc.stop()
        thread.join(15)


def test_mcp_start_reply_attachments_and_wait_deliverables(mcp_server, tmp_path):
    svc, conn, work, artifact = mcp_server
    svc.models["default"] = ScriptedModel([
        {"content": "Ready."},
        {"tools": [("present_file", {"path": str(artifact)})]},
        {"content": "Delivered artifact."},
        {"content": "Follow-up attachment received."},
    ])

    f1 = tmp_path / "input1.txt"
    f1.write_text("first input")
    f2 = tmp_path / "input2.txt"
    f2.write_text("second input")
    a1 = conn.add_attachment(str(f1))["attachment_id"]
    a2 = conn.add_attachment(str(f2))["attachment_id"]

    tools = ZeroClient(connection=conn)
    agent = tools.start_agent("Prepare", workspace=str(work))
    sid = agent["agent_id"]
    client = Timeline(connection=conn)
    r1 = client.submit(
        "Process input", session_id=sid,
        attachments=[a1],
        wait=True,
    )
    assert sid == r1["session_id"]
    assert r1["status"] == "answered"
    assert r1["reply"]["answer"] == "Delivered artifact."

    # MCP agents read surfaces present_file deliverable attachment refs in events.
    from protocol import entries as wire_entries

    is_err, detail = call(tools, "agents", {"action": "read", "agent_id": sid, "since_seq": 0})
    assert not is_err, detail
    presented = [
        item
        for ev in detail["events"]
        for item in wire_entries.attachments_of(ev)
        if item.get("name") == "out.txt"
    ]
    assert presented, detail["events"]

    # A file-only turn is visible through the same agent receipt.
    r2_started = client.submit(
        "",
        session_id=sid,
        attachments=[a2],
        wait=False,
    )
    is_err, waited2 = call(tools, "wait", {"agent_ids": [sid], "wait_seconds": 30})
    assert not is_err, waited2
    item2 = waited2["receipts"][0]
    assert item2["agent_id"] == sid
    assert item2["state"] == "idle"
    assert item2["reply"]["answer"] == "Follow-up attachment received."
    assert "events" not in item2
    assert not any(
        item.get("name") == "out.txt"
        for ev in tools.agents("read", sid, since_seq=r1["seq"])["events"]
        for item in wire_entries.attachments_of(ev)
    )
    assert r2_started["session_id"] == sid
