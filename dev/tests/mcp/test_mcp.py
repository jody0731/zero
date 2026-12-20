"""Agent orchestration over the stdio handshake and stateless JSON-RPC."""

import asyncio
import json
import re
import subprocess
import sys
import threading
from itertools import product
from pathlib import Path

import pytest
from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

import assembly
from apps.mcp import server as mcp_server
from apps.mcp.server import (
    HANDSHAKE_VERSIONS, PROMPTS, STATELESS_VERSIONS, McpServer,
    answer_text,
)
from client.connection import Connection, ProtocolError
from client.timeline import Timeline
from client.zero_client import ZeroClient
from dev.evalkit.scripted import ScriptedModel
from helpers import asks_for, attach_ask_when, in_process_server, server_process
from server.main import build_runtime
from server.server import Server

STATELESS = STATELESS_VERSIONS[0]
MODES = ("readOnly", "workspace", "full")
NETWORKS = ("off", "on")
BANNED_GUARDRAIL_RE = re.compile(
    r"\b(?:never|do not|don't|must|always|avoid|without|free of)\b",
    re.IGNORECASE,
)


def _init_git_repo(repo):
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    (repo / "README.md").write_text("hello\n")
    subprocess.run(["git", "add", "README.md"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)


@pytest.fixture
def zero(paths, tmp_path):
    """A running server whose sessions take their scripted model by title;
    `touch` asks."""
    models = {}

    def session(sid, info, log=None, ask=None):
        kwargs = {} if ask is None else {"ask": ask}
        client = models.get(info["title"]) or models["default"]
        built = assembly.server_session(
            paths, sid, info, log=log, client=client,
            instructions=None, workspace=Path(info["workspace"]),
            workspace_writes=True, **kwargs,
        )
        return attach_ask_when(built, asks_for("touch"), confinement=info.get("confinement"))

    runtime = build_runtime(paths, session, model="scripted")
    svc = Server(runtime, paths)
    svc.models = models
    ready = threading.Event()
    thread = threading.Thread(target=svc.serve, kwargs={"ready": ready})
    thread.start()
    assert ready.wait(10)
    (tmp_path / "work").mkdir()
    yield svc
    svc.stop()
    thread.join(15)


def rpc(server, method, params=None, msg_id=1):
    message = {"jsonrpc": "2.0", "id": msg_id, "method": method}
    if params is not None:
        message["params"] = params
    return server.answer(message)


def call(tools, name, arguments):
    """One tool call through ZERO's MCP answers: (is_error, data or text)."""
    reply = rpc(McpServer(lambda: tools), "tools/call",
                {"name": name, "arguments": arguments})
    result = reply["result"]
    if result["isError"]:
        return True, result["content"][0]["text"]
    assert json.loads(result["content"][0]["text"]) == result["structuredContent"]
    return False, result["structuredContent"]


def test_the_handshake_answers_each_version_and_its_newest_for_others():
    server = McpServer(lambda: None, release="9.9")
    for version in HANDSHAKE_VERSIONS:
        done = rpc(server, "initialize", {"protocolVersion": version,
                                          "capabilities": {}})["result"]
        assert done["protocolVersion"] == version
        assert done["serverInfo"] == {"name": "zero", "title": "Z.E.R.O.",
                                      "version": "9.9"}
        assert done["capabilities"] == {"tools": {"listChanged": False}}
        assert done["instructions"] == PROMPTS.text("instructions")
        assert "start_agent" in done["instructions"]
        assert "wait" in done["instructions"]
    done = rpc(server, "initialize", {"protocolVersion": "1999-01-01"})
    assert done["result"]["protocolVersion"] == HANDSHAKE_VERSIONS[-1]
    # A notification gets nothing back; so does a response
    assert server.answer({"jsonrpc": "2.0",
                          "method": "notifications/initialized"}) is None
    assert server.answer({"jsonrpc": "2.0", "id": 3, "result": {}}) is None
    assert rpc(server, "ping")["result"] == {}


def test_a_whole_request_carries_its_version_and_capabilities():
    server = McpServer(lambda: None)
    meta = {"_meta": {mcp_server.VERSION_KEY: STATELESS,
                      mcp_server.CAPABILITIES_KEY: {}}}
    found = rpc(server, "server/discover", meta)["result"]
    assert found["supportedVersions"] == [STATELESS]
    assert found["capabilities"] == {"tools": {"listChanged": False}}
    assert found["instructions"] == PROMPTS.text("instructions")
    listed = rpc(server, "tools/list", meta)["result"]
    assert len(listed["tools"]) == 5 and listed["resultType"] == "complete"
    missing = rpc(server, "tools/list", {"_meta": {
        mcp_server.VERSION_KEY: STATELESS}})["error"]
    assert missing["code"] == mcp_server.INVALID_PARAMS
    old = {"_meta": {mcp_server.VERSION_KEY: "2027-01-01",
                     mcp_server.CAPABILITIES_KEY: {}}}
    refused = rpc(server, "tools/list", old)["error"]
    assert refused["code"] == mcp_server.UNSUPPORTED_VERSION
    assert refused["data"] == {"supported": [STATELESS],
                               "requested": "2027-01-01"}


def test_bad_messages_get_json_rpcs_errors():
    server = McpServer(lambda: None)
    assert answer_text(server, "{not json")["error"]["code"] == -32700
    assert answer_text(server, "[]")["error"]["code"] == -32600
    assert rpc(server, "resources/list")["error"]["code"] == -32601
    for retired in ("rm_rf", "zero_start", "zero_wait", "zero_reply", "zero_stop",
                    "run_session", "wait_sessions", "manage_projects", "control_session", "read_session"):
        unknown = rpc(server, "tools/call", {"name": retired, "arguments": {}})
        assert unknown["error"]["code"] == -32602
        assert "unknown tool" in unknown["error"]["message"]
    batch = answer_text(server, json.dumps([
        {"jsonrpc": "2.0", "id": 1, "method": "ping"},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
    ]))
    assert batch == [{"jsonrpc": "2.0", "id": 1, "result": {}}]


def test_the_mcp_app_loads_no_mcp_library():
    code = ("import sys, apps.mcp.server; print(sorted(m for m in "
            "sys.modules if m.split('.')[0] in ('mcp', 'mcp_types', "
            "'starlette', 'pydantic', 'anyio')))")
    done = subprocess.run([sys.executable, "-c", code],
                          cwd=Path(mcp_server.__file__).parents[2],
                          capture_output=True, text=True, check=True)
    assert done.stdout.strip() == "[]"


def test_a_task_is_started_waited_for_and_answered(zero, paths, tmp_path):
    zero.models["Free disk?"] = ScriptedModel([{"content": "40 GB free"}])
    mcp = ZeroClient(connection=Connection(paths, source="mcp"))
    error, started = call(mcp, "start_agent", {
        "message": "Free disk?", "workspace": str(tmp_path / "work"),
        "mode": "workspace", "wait_seconds": 0,
    })
    assert not error and started["agent_id"]
    sid = started["agent_id"]
    error, waited = call(mcp, "wait", {
        "agent_ids": [sid],
    })
    assert not error and not waited["timed_out"]
    result = waited["receipts"][0]
    assert result["state"] == "idle"
    assert result["reply"]["answer"] == "40 GB free"
    assert result["agent_id"] == sid and result["ask"] is None
    assert result["usage"]["weighted_tokens"] >= 0


def test_mcp_workspace_crossing_needs_an_explicit_route(zero, paths, tmp_path):
    target = tmp_path / "outside"
    zero.models["Cross"] = ScriptedModel([
        {"tools": [("run_command", {"command": f"echo crossed > {target}", "outside_sandbox": True})]},
        {"content": "Finished"},
    ])
    mcp = ZeroClient(paths=paths, source="mcp")
    done = mcp.start_agent("Cross", workspace=str(tmp_path / "work"))
    assert done["state"] == "idle" and done["ask"] is None
    assert not target.exists()


def test_mcp_starts_sessions_in_all_pairs_and_reports_defaults(paths, tmp_path, monkeypatch):
    config = paths.home / "config.toml"
    config.write_text('mode = "readOnly"\nnetwork = "off"\nmodel = "scripted"\n')
    connection = Connection(paths, source="mcp")
    tools = ZeroClient(connection=connection)
    arguments = {"message": "Read.", "workspace": str(tmp_path), "wait_seconds": 0}
    with in_process_server(paths, [{"content": "Read."}], monkeypatch):
        for mode, network in product(MODES, NETWORKS):
            error, started = call(tools, "start_agent", {
                **arguments, "mode": mode, "network": network,
            })
            assert not error, started
            pins = started["settings"]
            assert (pins["mode"], pins["network"]) == (mode, network)
            runs = connection.runs_with(started["agent_id"])
            assert (runs["mode"], runs["network"]) == (mode, network)
        # The fallback audience for questions is separate from crossing admission.
        error, started = call(tools, "start_agent", arguments)
        assert not error
        assert started["settings"]["mode"] == "workspace"
        assert started["settings"]["network"] == "on"
        assert connection.read(started["agent_id"], limit=0)["effective_pins"]["ask_policy"] == "park_for_user"
        for field, choices in (("mode", MODES), ("network", NETWORKS)):
            error, reason = call(tools, "start_agent", {**arguments, field: "unknown"})
            assert error and all(choice in reason for choice in choices)


def test_mcp_explicit_mode_leaves_the_default_untouched(
    paths, tmp_path, monkeypatch,
):
    config = paths.home / "config.toml"
    config.write_text('mode = "workspace"\nnetwork = "on"\nmodel = "scripted"\n'
                      'custom = "keep"\njudge_model = "retired"\n')
    original = config.read_bytes()
    connection = Connection(paths, source="mcp")
    tools = ZeroClient(connection=connection)
    arguments = {"message": "Read.", "workspace": str(tmp_path)}
    with in_process_server(paths, [{"content": "Read."}], monkeypatch) as server:
        # Explicit mode succeeds while the config remains untouched on disk.
        error, result = call(tools, "start_agent", {
            **arguments, "mode": "full", "network": "off", "wait_seconds": 50,
        })
        assert not error
        assert result["settings"]["mode"] == "full"
        assert result["settings"]["network"] == "off"
        assert result["state"] == "idle"
        assert result["reply"]["answer"] == "Read."
        host = server.runtime.harness(result["agent_id"]).tool_context["sandbox"]
        assert host.mount_plan().hidden == () and host.mount_plan().network == "off"
        assert connection.hello()["mode"] == "workspace"
        assert config.read_bytes() == original
        # Default MCP session uses workspace + on.
        error, default_res = call(tools, "start_agent", {**arguments, "wait_seconds": 50})
        assert not error and default_res["settings"]["mode"] == "workspace"
        assert default_res["settings"]["network"] == "on"
        confined = server.runtime.harness(default_res["agent_id"]).tool_context["sandbox"]
        assert set(confined.mount_plan().hidden) == set(paths.control)


def test_zero_mcp_execs_its_own_entry_and_the_cli_loads_no_mcp(monkeypatch):
    from apps.cli import main as zero

    run = []
    monkeypatch.setattr("os.execv", lambda path, argv: run.append(argv))
    zero.main(["mcp", "serve"])
    assert run == [[sys.executable, "-I", "-B", "-X", "utf8", str(zero.MCP_SCRIPT)]]
    # `zero mcp` alone is a usage error: serve is its one action
    with pytest.raises(SystemExit) as stopped:
        zero.main(["mcp"])
    assert stopped.value.code == 2 and len(run) == 1
    assert zero.MCP_SCRIPT.is_file()
    # The CLI, imported whole, has loaded nothing of the MCP app or mcp
    code = ("import sys, apps.cli.main, apps.tui.app; print(sorted(m for m in "
            "sys.modules if m.split('.')[0] == 'mcp' or "
            "m.startswith('apps.mcp')))")
    done = subprocess.run([sys.executable, "-c", code], cwd=zero.ROOT,
                          capture_output=True, text=True, check=True)
    assert done.stdout.strip() == "[]"


def test_the_mcp_entry_runs_as_a_script():
    from apps.cli import main as zero

    # Its imports resolve from anywhere: it serves until stdin closes
    done = subprocess.run([sys.executable, str(zero.MCP_SCRIPT)], cwd="/",
                          input="", capture_output=True, text=True, timeout=30)
    assert "Traceback" not in done.stderr, done.stderr


def test_the_mcp_librarys_own_client_works_zero_mcp_serve(paths, tmp_path):
    """`zero mcp serve` on stdio, as Claude Code runs it, with the MCP
    library's client: the handshake, the five tools, a task done."""
    from apps.cli import main as zero_cli

    async def go():
        params = StdioServerParameters(
            command=sys.executable, args=[str(zero_cli.MCP_SCRIPT)],
            env={"ZERO_HOME": str(paths.home), "PATH": "/usr/bin:/bin"})
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as client:
                init = await client.initialize()
                names = [tool.name for tool in (await client.list_tools()).tools]
                done = await client.call_tool("start_agent", {
                    "message": "Two and two?",
                    "workspace": str(tmp_path / "work"),
                    "mode": "workspace",
                    "wait_seconds": 50,
                })
                assert not done.is_error, done.content
                return init.instructions, names, done.structured_content
    with server_process(paths, tmp_path, [{"content": "four"}]):
        instructions, names, done = asyncio.run(go())
    assert instructions == PROMPTS.text("instructions")
    assert names == [tool["name"] for tool in PROMPTS.mcp_tools()]
    assert done["state"] == "idle" and done["reply"]["answer"] == "four"


def test_server_keeps_caller_ceiling_on_queued_and_recovered_turns(zero, paths, tmp_path):
    import time

    started_turn = threading.Event()
    release_turn = threading.Event()

    class BlockingModel(ScriptedModel):
        def take(self, api, model, shown, options, kind, stream):
            if any("hold busy" in str(m) for m in shown):
                started_turn.set()
                release_turn.wait(timeout=5)
                self.script.insert(0, {"content": "busy done"})
            elif not self.script:
                self.script.append({"content": "ok"})
            return super().take(api, model, shown, options, kind, stream)

    work = tmp_path / "r1_work"
    work.mkdir()
    zero.models["default"] = BlockingModel([])
    conn = Connection(paths, source="mcp")
    restricted = Timeline(connection=conn.with_context(ceiling={"max_mode": "readOnly", "max_network": "off"}))
    zc = Timeline(connection=conn)
    parent = zc.submit("parent park", workspace=str(work), mode="full", network="on", ask_policy="park_for_user")
    parent_id = parent["session_id"]
    fork = zc.submit("inherit", fork_session_id=parent_id)
    assert fork["effective_pins"]["ask_policy"] == "park_for_user"
    with pytest.raises(ProtocolError, match="ceiling"):
        restricted.submit("wide", fork_session_id=parent_id)
    narrow = restricted.submit("narrow", fork_session_id=parent_id, mode="readOnly", network="off")
    assert narrow["effective_pins"]["mode"] == "readOnly" and narrow["effective_pins"]["network"] == "off"
    with pytest.raises(ProtocolError, match="ceiling"):
        restricted.edit(parent_id, "update", model="scripted")
    for action, kwargs in (
        ("stop", {"mode": None}), ("stop", {"keep_branch": None}), ("cleanup_worktree", {"model": None}),
        ("update", {"keep_branch": None}), ("update", {"force": None}), ("update", {"model": None}),
        ("update", {"mode": None}), ("update", {}),
    ):
        with pytest.raises(ValueError):
            zc.edit(parent_id, action, **kwargs)
    assert zc.edit(parent_id, "update", effort=None)["effective_pins"]["effort"] == "default"
    busy = zc.submit("hold busy", session_id=parent_id, wait=False)
    assert busy["status"] == "running"
    assert started_turn.wait(3)
    try:
        with pytest.raises(ProtocolError, match="ceiling"):
            restricted.submit("steer", session_id=parent_id, mode="readOnly", network="off", wait=False)
    finally:
        release_turn.set()
    assert not zc.wait([parent_id], timeout_seconds=10)["timed_out"]
    # R2 #8: Explicit `ceiling: null` is rejected by Protocol 13 server parser.
    null_ceiling_reply = conn.reply_to({
        "message": "server/hello",
        "ceiling": None,
    })
    assert null_ceiling_reply["ok"] is False and "ceiling" in null_ceiling_reply["error"]

    # R2 #1 & A1 #1: Persisted caller ceiling fails a queued turn BEFORE applying
    # continuation_overrides and WITHOUT logging a replayable user prompt!
    started_turn.clear()
    release_turn.clear()
    narrow_sess = zc.submit(
        "seed narrow", workspace=str(work), mode="readOnly", network="off",
        ask_policy="park_for_user", wait=True,
    )
    nsid = narrow_sess["session_id"]
    hold_narrow = zc.submit("hold busy", session_id=nsid, wait=False)
    assert started_turn.wait(timeout=3)
    refused_secret = "SECRET_REFUSED_QUEUED_PROMPT_9182"
    try:
        # Restricted caller queues a follow-up with continuation_overrides (ask_policy)
        # while session is readOnly/off.
        queued_ack = restricted.connection.send(
            refused_secret, session=nsid, when_busy="queue",
            ask_policy="return_to_caller",
        )
        assert queued_ack["handled_as"] == "queued"
        # Owner widens session to full/on before queued turn executes.
        zc.edit(nsid, "update", mode="full", network="on")
    finally:
        release_turn.set()
    # Wait until both turns finish; the queued restricted turn must fail with ceiling error!
    settled_narrow = zc.wait(
        [{"session_id": nsid, "after_seq": hold_narrow["seq"]}], timeout_seconds=10,
    )
    assert not settled_narrow["timed_out"]
    deadline_q = time.monotonic() + 5.0
    failed_queued = []
    hist = []
    while time.monotonic() < deadline_q:
        hist = zc.read(nsid, after_seq=0, limit=100)["events"]
        failed_queued = [
            ev for ev in hist
            if (ev.get("entry") or {}).get("type") == "sessions/turn_end"
            and (ev.get("entry") or {}).get("fields", {}).get("outcome") == "failed"
            and "ceiling" in (ev.get("entry") or {}).get("fields", {}).get("detail", "")
        ]
        if failed_queued:
            break
        time.sleep(0.05)
    assert failed_queued, "queued turn must fail closed when owner widens session past stored ceiling"
    # (a) Refused continuation_overrides did NOT mutate widened session pins.
    after_refusal = zc.read(nsid, limit=1)
    assert after_refusal["effective_pins"]["ask_policy"] == "park_for_user"
    assert after_refusal["effective_pins"]["mode"] == "full"
    # (b) Refused prompt was NOT logged as chat/user_message and is NOT replayed on next turn.
    assert not any(
        (ev.get("entry") or {}).get("type") == "chat/user_message"
        and refused_secret in str((ev.get("entry") or {}).get("fields", {}))
        for ev in hist
    )
    next_after = zc.submit("clean follow up", session_id=nsid, wait=True)
    assert next_after["status"] == "answered"
    assert refused_secret not in str(zero.models["default"].calls[-1])

    # A1 #2: Recovered-harness steer filtering & widened parked-reply refusal.
    state_ns = zero.runtime.state(nsid)
    with state_ns.lock:
        state_ns.active_turn_mode = None
        state_ns.active_turn_network = None
    zero.runtime.turn_runner._install_session(
        nsid, state_ns.harness,
        {"id": nsid, "mode": "full", "network": "on", "model": "scripted",
         "workspace": str(work), "title": "t", "source": "mcp"},
    )
    with state_ns.lock:
        assert state_ns.active_turn_mode == "full"
        assert state_ns.active_turn_network == "on"

    # Verify take_reply refuses a capped caller's reply into a wider restored harness,
    # leaving the parked ask open for an authorized caller.
    from core.control import Control
    parked_sess = zc.submit(
        "seed parked", workspace=str(work), mode="full", network="on",
        ask_policy="park_for_user", wait=True,
    )
    psid = parked_sess["session_id"]
    p_turn_id = "parked-turn-a1-2"
    p_lock = zero.runtime.session_lock(psid)
    p_lock.acquire()
    try:
        p_log = zero.runtime.log(psid, lock=p_lock)
        p_log.append("user", inbox=p_turn_id, source="cli", text="do full ask")
        ask_rec = p_log.append(
            "ask", tool="run_command", command="touch x", why="test",
            reason="outside workspace", about="run_command", choices=["yes", "no"],
        )
        zero.runtime.store.admit(
            p_turn_id, psid, "user", "cli",
            {"text": "do full ask", "request_hash": "h1", "handled_as": "started"},
        )
        p_turn_row = zero.runtime.store.inbox_row(p_turn_id)
        zero.runtime.store.begin(p_turn_row["arrival"], psid)
        zero.runtime.store.park(psid, ask_rec, p_turn_id)
        # Simulate stale narrower DB row while the log header has mode="full", network="on".
        zero.runtime.store.update_session(psid, mode="readOnly", network="off")
        zero.runtime.state(psid).clear_harness()
        reply_id = "capped-reply-a1-2"
        zero.runtime.store.admit(
            reply_id, psid, "user", "mcp",
            {
                "text": "yes",
                "reply_to": ask_rec.entry.id,
                "choice": "yes",
                "request_hash": "h2",
                "handled_as": "reply",
                "ceiling": {"max_mode": "readOnly", "max_network": "off"},
            },
        )
        reply_row = zero.runtime.store.inbox_row(reply_id)
        assert reply_row is not None
        zero.runtime.turn_runner.take_reply(
            psid, reply_row, ask_rec, p_turn_id, p_log, Control(),
        )
    finally:
        p_lock.release()
    # Parked ask MUST remain open (refused delivery) and reply row marked done.
    assert zero.runtime.store.open_ask(psid) is not None
    assert zero.runtime.store.inbox_row(reply_id)["status"] == "done"


def test_five_operations_share_python_signatures_and_static_complete_schemas():
    import inspect
    from zero import ZeroClient as package
    from zero.client import ZeroClient as public

    assert package is public is ZeroClient
    names = ["start_agent", "agents", "message", "wait", "board"]
    tools = rpc(McpServer(lambda: None), "tools/list")["result"]["tools"]
    assert [tool["name"] for tool in tools] == names
    assert {name for name in dir(ZeroClient) if not name.startswith("_")} == set(names)
    assert "anyOf" not in json.dumps(tools)
    assert not BANNED_GUARDRAIL_RE.search(PROMPTS.text("instructions") + json.dumps(tools))
    assert {"from_user", "waiting_for_answer", "waiting_for_user"} <= set(PROMPTS.text("instructions").split())
    for tool in tools:
        schema = tool["inputSchema"]
        assert schema["additionalProperties"] is False
        parameters = inspect.signature(getattr(public, tool["name"])).parameters
        assert set(parameters) == {"self", *schema["properties"]}
        for key, field in schema["properties"].items():
            assert bool(field["description"].strip())
            if "default" in field:
                assert parameters[key].default == field["default"]
            if key == "wait_seconds":
                assert (field["default"], field["minimum"], field["maximum"]) == (50, 0, 3600)
    assert tools[0]["inputSchema"]["properties"]["mode"]["enum"] == list(MODES)
    assert tools[0]["inputSchema"]["properties"]["network"]["enum"] == list(NETWORKS)
    assert tools[0]["inputSchema"]["required"] == ["message"]
    assert tools[1]["inputSchema"]["required"] == ["action"]
    assert tools[1]["inputSchema"]["properties"]["action"]["enum"] == ["list", "read", "stop", "archive"]
    assert tools[2]["inputSchema"]["required"] == ["agent_id", "message"]
    assert tools[3]["inputSchema"]["required"] == ["agent_ids"]
    assert tools[4]["inputSchema"]["properties"]["action"]["enum"] == ["open", "post", "read"]
    actor = mcp_server.stdio_actor_from_client_info({"clientInfo": {"name": "Claude Code"}})
    assert actor["id"].startswith("mcp:stdio-") and actor["label"] == "Claude Code"


def test_schema_mismatches_stop_before_contacting_the_server(paths):
    touched = []
    client = ZeroClient(paths=paths, ensure=lambda: touched.append(True))
    for tool in PROMPTS.mcp_tools():
        name = tool["name"]
        schema = tool["inputSchema"]
        base = {k: "example" for k in schema["required"]}
        if name == "wait":
            base["agent_ids"] = ["example"]
        if name == "agents":
            base["action"] = "list"
        if name == "board":
            base["action"] = "open"
        for required in schema["required"]:
            assert call(client, name, {k: v for k, v in base.items() if k != required})[0]
        for key, descriptor in schema["properties"].items():
            bad = [None, 1 if descriptor["type"] == "boolean" else False]
            if descriptor["type"] == "array":
                bad.append([1])
            if "enum" in descriptor:
                bad.append("unexpected")
            if "minimum" in descriptor:
                bad.append(descriptor["minimum"] - 1)
            if "maximum" in descriptor:
                bad.extend([descriptor["maximum"] + 1, 10**400])
            for value in bad:
                assert call(client, name, {**base, key: value})[0], (name, key, value)
        assert call(client, name, {**base, "other": "unknown"})[0]
    for fields in ({"action": "read"}, {"action": "list", "agent_id": "wrong"},
                   {"action": "stop", "agent_id": "a", "discard_changes": True}):
        assert call(client, "agents", fields)[0]
    assert not touched


def test_mcp_fork_worktree_cursor_human_message_and_permissions(zero, paths, tmp_path):
    root = tmp_path / "code"
    _init_git_repo(root)
    human = Connection(paths, source="cli")
    project = human.add_project(str(root), "Demo")
    pid = project["project_id"]
    assert any(p["project_id"] == pid for p in human.projects())
    assert human.rename_project(pid, "DemoRenamed")["name"] == "DemoRenamed"
    conn = Connection(paths, source="mcp")
    mcp = ZeroClient(connection=conn)
    other = ZeroClient(paths=paths, source="independent")
    zero.models["default"] = ScriptedModel([
        {"content": "first"}, {"content": "second"}, {"content": "Compaction for a new frame."},
        {"content": "forked"}, {"content": "seen"},
    ])
    (paths.home / "config.toml").write_text("subagents = false\n")
    error, first = call(mcp, "start_agent", {
        "message": "Start", "workspace": str(root), "place": "worktree", "frame": "Review the change.",
    })
    assert not error and first["state"] == "idle", first
    assert first["reply"] == {"answer": "first", "data": None}
    assert first["git_state"]["head_sha"] and first["worktree"]["path"] != str(root)
    assert first["settings"]["subagents"] is True
    sid = first["agent_id"]
    assert conn.read(sid, limit=0)["project_id"] == pid
    assert other.agents("list")["agents"] == []
    for name, fields in (
        ("agents", {"action": "read", "agent_id": sid}), ("agents", {"action": "stop", "agent_id": sid}),
        ("wait", {"agent_ids": [sid]}), ("start_agent", {"message": "X", "fork_from": sid}),
        ("message", {"agent_id": sid, "message": "X"}),
    ):
        err, reason = call(other, name, fields)
        assert err and "contacts" in reason, reason
    err, reason = call(mcp, "message", {"agent_id": sid, "message": "Stale", "expected_seq": 0})
    assert err and str(first["seq"]) in reason
    assert mcp.agents("read", sid)["seq"] == first["seq"]
    for selection in ({"model": "unknown/model"}, {"effort": "unknown"}):
        assert call(mcp, "start_agent", {"message": "Test", **selection})[0]
    second = mcp.message(sid, "Continue", mode="readOnly", expected_seq=first["seq"])
    assert second["reply"]["answer"] == "second" and second["settings"]["mode"] == "readOnly"
    with pytest.raises(ProtocolError, match="ceiling"):
        mcp.start_agent("Outside", workspace=str(root), fork_from=sid, fork_seq=first["seq"])
    fork = mcp.start_agent("Copy", workspace=first["workspace"], fork_from=sid, fork_seq=first["seq"])
    assert fork["agent_id"] != sid and fork["reply"]["answer"] == "forked"
    assert human.send("Cockpit message", session=sid)["ok"]
    assert zero.runtime.wait(timeout=5)
    first_page = mcp.agents("read", sid, limit=1)
    assert [item["message"] for item in first_page["from_user"]] == ["Cockpit message"]
    assert first_page["has_more"] and len(first_page["events"]) == 1
    next_page = mcp.agents("read", sid, since_seq=first_page["events"][0]["seq"])
    assert next_page["from_user"] == [] and not next_page["has_more"]
    assert next_page["reply"]["answer"] == "seen"
    assert any(item["state"] == "idle" for item in mcp.agents("list", workspace=first["workspace"], state="idle")["agents"]
               if item["agent_id"] == sid)
    error, closed = call(mcp, "agents", {"action": "archive", "agent_id": sid})
    assert not error and closed["worktree"]["cleaned"], closed
    assert not Path(first["worktree"]["path"]).exists()
    assert human.remove_project(pid)["ok"]


def test_board_roundtrip_through_mcp_and_python(zero, paths):
    mcp = ZeroClient(paths=paths, source="mcp")
    err, opened = call(mcp, "board", {"action": "open", "name": "Group"})
    assert not err, opened
    fields = {"board_id": opened["board_id"]}
    err, post = call(mcp, "board", {"action": "post", "message": "@all ready", **fields})
    assert not err and post["seq"] == 1
    assert call(mcp, "board", {"action": "read", **fields})[1]["posts"] == [post]
    assert mcp.board("read", **fields)["posts"] == [post]


@pytest.mark.parametrize("responder", ["caller", "human"])
def test_shared_question_on_the_human_timeline(zero, paths, tmp_path, responder):
    zero.models["Make it."] = ScriptedModel([
        {"tools": [("run_command", {"command": "touch made"})]}, {"content": "made it"},
    ])
    mcp = ZeroClient(paths=paths, source="mcp")
    parked = mcp.start_agent("Make it.", workspace=str(tmp_path / "work"),
                             mode="workspace", ask_policy="park_for_user")
    sid = parked["agent_id"]
    assert parked["state"] == "waiting_for_answer"
    assert parked["ask"]["command"] == "touch made"
    ask_id = parked["ask"]["id"]
    assert not (tmp_path / "work" / "made").exists()
    if responder == "human":
        human = Connection(paths, source="cli")
        assert human.send("yes", session=sid, reply_to=ask_id, choice="yes")["ok"]
        done, = mcp.wait([sid])["receipts"]
    else:
        done = mcp.message(sid, "yes", choice="yes", ask_id=ask_id)
    assert done["state"] == "idle" and done["reply"]["answer"] == "made it"
    assert (tmp_path / "work" / "made").exists()


def test_partial_model_choices_use_the_visible_agent_without_consuming_user_mail(
    zero, paths, tmp_path, monkeypatch,
):
    zero.models["default"] = ScriptedModel([{"content": "ok"}] * 6)
    client = ZeroClient(paths=paths, source="one")
    stranger = ZeroClient(paths=paths, source="other")
    selections = []
    route = "scripted"
    monkeypatch.setattr(ZeroClient, "_certify_selection",
                        lambda self, model, effort: selections.append((model, effort)))
    first = client.start_agent("Inspect", workspace=str(tmp_path / "work"), model=route, effort="high")
    sid = first["agent_id"]
    assert first["state"] == "idle", first
    monkeypatch.setattr(zero.runtime, "_model", "new-default")
    assert Connection(paths, source="cli").send("From the cockpit", session=sid)["ok"]
    assert zero.runtime.wait(timeout=5)
    with pytest.raises(ProtocolError, match="contacts"):
        stranger.message(sid, "Different caller", effort="low")
    with pytest.raises(ValueError, match="wait_seconds"):
        client.message(sid, "Invalid wait", effort="low", wait_seconds=-1)
    assert selections == [(route, "high")]
    followup = client.message(sid, "Continue", effort="low")
    assert followup["state"] == "idle", followup
    assert [m["message"] for m in followup["from_user"]] == ["From the cockpit"]
    assert not client.agents("read", sid)["from_user"]
    assert selections[-1] == (route, "low")
    fork = client.start_agent("Copy", workspace=first["workspace"], fork_from=sid, model=route)
    assert fork["state"] == "idle", fork
    assert selections[-1] == (route, "low")
    assert fork["settings"]["effort"] == "low"


@pytest.mark.parametrize("count", [2, 37])
def test_stdio_bounds_parallel_calls_and_drains_replies_on_eof(paths, monkeypatch, count):
    from concurrent.futures import ThreadPoolExecutor
    from io import StringIO
    from types import SimpleNamespace

    calls, launches = [], []
    admitted, release = threading.Event(), threading.Event()
    lock = threading.Lock()

    def answer(path, payload, timeout):
        with lock:
            calls.append(payload["actor"])
            if len(calls) == 2:
                admitted.set()
        assert release.wait(5)
        return {"ok": True, "agents": []}

    requests = [
        {"method": "initialize", "params": {"protocolVersion": HANDSHAKE_VERSIONS[-1],
                                            "clientInfo": {"name": "test"}}},
        *[{"method": "tools/call", "params": {"name": "agents", "arguments": {"action": "list"}}}
          for _ in range(count)],
    ]
    incoming = StringIO("".join(json.dumps(dict(r, jsonrpc="2.0", id=i)) + "\n"
                                for i, r in enumerate(requests)))
    output = StringIO()
    monkeypatch.setattr(mcp_server, "sys", SimpleNamespace(stdin=incoming, stdout=output))
    monkeypatch.setattr(mcp_server, "MAX_CALLS", 2)
    monkeypatch.setattr("client.launcher.ensure_server", launches.append)
    monkeypatch.setattr("client.connection.request", answer)
    with ThreadPoolExecutor(1) as pool:
        serving = pool.submit(mcp_server.serve)
        try:
            assert admitted.wait(5)
            assert len(calls) == 2 and not serving.done()
        finally:
            release.set()
        assert serving.result(5) == 0
    replies = [json.loads(line) for line in output.getvalue().splitlines()]
    assert len(launches) == 1 and len(calls) == count
    assert sorted(r["id"] for r in replies) == list(range(count + 1))
    assert all("result" in r and not r["result"].get("isError") for r in replies)
    assert all(actor["label"] == "test" for actor in calls)
