"""MCP servers: the user's list, the adapter, the door to running servers
(a real MCP server on the SDK, server_for_tests.py, over stdio and HTTP), a
session's tools and asks, and the `mcp` messages. Only the model is
scripted."""

import asyncio
import json
import socket
import subprocess
import sys
import threading
import time
from concurrent.futures import Future
from pathlib import Path
from types import SimpleNamespace

import pytest
from helpers import tool_results

import assembly
from core import entries, tools
from core.asking import PARK
from core.control import Stopped
from components.mcp_servers import adapter, cache, connections, listed
from components.mcp_servers.connections import (
    FAILED, GONE, IDLE, READY, TOOLS_PERCENT, McpServers, Server,
)
from components.mcp_servers.service import McpServersService
import mcp
from mcp import MCPError, types as mcp_types
from mcp.client import streamable_http
from mcp.types.version import KNOWN_PROTOCOL_VERSIONS
from mcp.types import (
    BlobResourceContents, CallToolResult, EmbeddedResource, ImageContent,
    ResourceLink, TextContent, TextResourceContents, Tool,
)

SERVER = Path(__file__).with_name("server_for_tests.py")
LIMITS = {"mcp_start_seconds": 20, "mcp_call_seconds": 10, "mcp_idle_seconds": 300}
# The test server's own tools, less its spares
SMALL = ("echo", "add", "nap", "fail", "die", "whoami")


def entry(name="tests", *flags, **fields):
    return listed.Entry(name=name, command=sys.executable,
                        args=(str(SERVER), *flags), **fields)


@pytest.fixture
def door(tmp_path):
    """A door on a list of the test's own; stopped at the end, its tools
    taken back."""
    made = []

    def make(*entries, limits=LIMITS, eager=True):
        path = tmp_path / f"list-{len(made)}.toml"
        for e in entries:
            listed.add(e, path)
        found = McpServers(lambda: path, limits, version="test")
        found.start()
        if eager:
            for e in entries:
                found.start_server(e)
            found.wait_started(30)
        made.append(found)
        return found

    yield make
    for found in made:
        found.stop()
    assert not tools.FOUND


def context(door, chars=10_000_000):
    return {"mcp_servers": door, "line_chars": lambda: chars}


def test_transport_errors_use_codes_and_preserve_application_errors(tmp_path):
    registry = McpServers(lambda: tmp_path / "servers.toml", LIMITS)
    server = Server(entry(cwd=str(tmp_path)))
    server.state = READY
    server.client = object()
    try:
        message = "Screen capture timed out. Viewer connection closed."
        failure = MCPError(code=-32603, message=message)
        assert registry._operation_failed(server, server.generation, failure, 3) == message
        assert server.state == READY
        for cause in (TimeoutError(), MCPError(code=mcp_types.REQUEST_TIMEOUT, message="late")):
            group = ExceptionGroup("tasks", [cause])
            assert registry._operation_failed(server, server.generation, group, 3) == (
                connections.TIMED_OUT.format(seconds=3)
            )
            assert server.state == READY
        closed = MCPError(code=mcp_types.CONNECTION_CLOSED, message="gone")
        registry._operation_failed(server, server.generation, closed, 3)
        assert server.state == GONE
    finally:
        registry.stop()


@pytest.mark.parametrize("during_listing", [False, True])
def test_confined_stdio_reports_one_launch_failure(tmp_path, monkeypatch, during_listing):
    registry = McpServers(lambda: tmp_path / "servers.toml", LIMITS)
    server = Server(entry(cwd=str(tmp_path)))
    error = "bwrap: setup failed"
    starts = []

    def stdio_client(parameters, errlog):
        from operating_system.linux import sandbox as linux
        args = linux.command(parameters.prepare(errlog))
        starts.append(args)
        assert "--unshare-net" in args
        assert "--disable-userns" in args
        return errlog

    class Client:
        protocol_version = "test"
        server_info = None

        def __init__(self, stderr, **options):
            self.stderr = stderr

        async def __aenter__(self):
            print(error, file=self.stderr, flush=True)
            if not during_listing:
                raise RuntimeError("Connection closed")
            return self

        async def __aexit__(self, *error):
            pass

        async def list_tools(self, **options):
            if during_listing:
                raise RuntimeError("Listing failed")
            server.stopping.set()
            return SimpleNamespace(tools=[], next_cursor=None)

    async def run_here(fn, *args, **kwargs):
        return fn(*args, **kwargs)

    monkeypatch.setattr(connections, "stdio_client", stdio_client)
    monkeypatch.setattr(mcp, "Client", Client)
    # There is no child process left holding the pipe in this fixture.
    monkeypatch.setattr(asyncio, "to_thread", run_here)
    asyncio.run(registry.serve(server))

    assert server.started.is_set() and server.client is None
    assert server.state == FAILED and len(starts) == 1
    assert error in server.error


def test_network_filters_one_shared_registry_and_a_session_switch(tmp_path, make_runtime, monkeypatch):
    from test_runtime import send

    registry = McpServers(lambda: tmp_path / "servers.toml", LIMITS)
    networks = ("off", "on")
    together = threading.Barrier(len(networks), timeout=2)
    calls = []

    class Client:
        def __init__(self, name):
            self.name = name

        async def call_tool(self, name, args, **options):
            if self.name == "confined" and args["session"] != "switched":
                together.wait()
            calls.append((self.name, args["session"]))
            return CallToolResult(content=[TextContent(type="text", text="MCP fixture")])

    def complete(call, loop):
        future = Future()

        def run():
            try:
                future.set_result(asyncio.run(call))
            except Exception as error:
                future.set_exception(error)

        threading.Thread(target=run, daemon=True).start()
        return future

    # The fixture's clients answer in process without the SDK's transport loop.
    registry.loop = SimpleNamespace(is_closed=lambda: False, is_running=lambda: True)
    monkeypatch.setattr(asyncio, "run_coroutine_threadsafe", complete)

    def fake_launch(server):
        server.generation += 1
        server.client = Client(server.entry.name)
        server.state = READY
        server.started.set()
        return server.generation

    monkeypatch.setattr(registry, "launch", fake_launch)

    names = {}
    for listed_server in (entry("confined"), entry("outside", outside_sandbox=True),
                          listed.Entry(name="remote", url="https://example.org/mcp")):
        server = Server(listed_server)
        server.client = Client(listed_server.name)
        server.state = READY
        server.started.set()
        registry.servers[listed_server.name] = server
        registry.offer(server, [Tool(name="echo", inputSchema={
            "type": "object", "properties": {"session": {"type": "string"}},
            "required": ["session"],
        })])
        names[listed_server.name] = adapter.tool_name(listed_server.name, "echo")
        if server.sandbox is not None:
            assert server.sandbox.no_changes and not server.sandbox.allow_network

    def script(label):
        return [
            {"tools": [(names["confined"], {"session": label})]},
            {"tools": [("call_tool", {"name": names["remote"], "arguments": {"session": label}})]},
            {"tools": [(names["outside"], {"session": label})]},
            {"content": "Checked MCP."},
        ]

    from dev.evalkit.scripted import ScriptedModel

    models = {network: ScriptedModel(script(network) + (script("switched") if network == "off" else []))
              for network in networks}
    runtime = make_runtime(models)
    service = runtime.services["mcp_servers"]
    service.door = registry
    monkeypatch.setattr(service, "begin", lambda: None)
    monkeypatch.setattr(service, "shutdown", lambda: None)
    try:
        sessions = {network: send(runtime, network, mode="full", network=network)["session"]
                    for network in networks}
        runtime.start()
        assert runtime.wait(timeout=3)
        for network, sid in sessions.items():
            session = runtime.harness(sid)
            advertised = {schema["function"]["name"] for schema in session.tool_schemas()}
            deferred_context = {**session.tool_context, "line_chars": lambda: 0}
            deferred_context["deferred_tools"] = lambda: tools.deferred(deferred_context)
            deferred = {name for name, _ in tools.deferred(deferred_context)}
            expected = set(names.values()) if network == "on" else {names["confined"]}
            assert advertised & set(names.values()) == deferred == expected
            found = tools.run("search_tools", {"name": names["remote"]}, deferred_context)
            assert found.fields.get("tools", ()) == ((names["remote"],) if network == "on" else ())
            assert found.failed is (network != "on")
            if network != "on":
                assert sum("requires network on" in result for result in tool_results(session)) == 2
        assert set(calls) == {("confined", network) for network in networks} | {("outside", "on"), ("remote", "on")}
        sid = sessions["off"]
        runtime.set_session(sid, network="on")
        send(runtime, "With network on", session=sid)
        assert runtime.wait(timeout=3)
        assert set(calls[-3:]) == {(name, "switched") for name in names}
    finally:
        runtime.stop(timeout=3)
        runtime.store.close()
        for server in registry.servers.values():
            registry.withdraw(server)


# ------------------------------------------------------------ the list


def test_the_list_reads_what_it_can_and_names_the_rest():
    found = listed.parse("""
file_format = 9

[rea]
command = "rea"
args = ["mcp"]
call_seconds = 450
colour = "blue"

[rea.env]
JAVA_HOME = "/jvm"

[docs]
url = "https://example.org/mcp"

[both]
command = "x"
url = "https://example.org"

[neither]
args = ["x"]

["bad name"]
command = "x"

[typed]
command = "x"
args = "not a list"
""")
    assert [e.name for e in found.entries] == ["rea", "docs", "typed"]
    rea = found.named("rea")
    assert rea.transport == "stdio" and rea.args == ("mcp",)
    assert rea.env == {"JAVA_HOME": "/jvm"} and rea.call_seconds == 450
    assert found.named("docs").transport == "http"
    assert found.named("typed").args == ()
    said = "\n".join(found.notes)
    assert "newer ZERO" in said and "`colour`" in said
    assert "[both]: it needs a command or a url" in said
    assert "[neither]" in said and "bad name" in said
    assert "[typed]: `args` isn't a list of strings" in said


def test_add_and_remove_keep_the_users_other_lines(tmp_path):
    path = tmp_path / "mcp_servers.toml"
    listed.add(listed.Entry(name="one", command="a", env={"K": "v"}), path)
    assert path.stat().st_mode & 0o777 == 0o600
    text = path.read_text().replace("[one]", "# my own words\n[one]")
    path.write_text(text)
    listed.add(listed.Entry(name="two", url="https://x/mcp",
                            headers={"Authorization": "Bearer t"}), path)
    with pytest.raises(ValueError, match="listed already"):
        listed.add(listed.Entry(name="one", command="b"), path)
    listed.remove("one", path)
    text = path.read_text()
    assert "# my own words" in text and "[one" not in text
    assert listed.read(path).named("two").headers == {"Authorization": "Bearer t"}
    with pytest.raises(LookupError):
        listed.remove("one", path)


def test_an_entry_shown_leaves_out_its_secrets():
    shown = listed.Entry(name="x", url="https://x", headers={"A": "secret"},
                         ).shown()
    assert shown["headers"] == ["A"] and "secret" not in json.dumps(shown)


def test_an_entry_is_copied_from_claude_codes_or_codexs_list(paths):
    home = Path.home()
    (home / ".claude.json").write_text(json.dumps({"mcpServers": {
        "rea": {"type": "stdio", "command": "/bin/rea", "args": ["mcp"],
                "env": {"JAVA_HOME": "/jvm"}},
        "old": {"type": "sse", "url": "https://x/sse"},
    }}))
    (home / ".codex").mkdir()
    (home / ".codex" / "config.toml").write_text(
        '[mcp_servers.rea]\ncommand = "/bin/rea"\nargs = ["mcp"]\n'
        'startup_timeout_sec = 30\ntool_timeout_sec = 450\n'
        'env_vars = ["TOKEN"]\nenabled_tools = ["open_binary"]\n')
    rea, notes = listed.from_agent("claude", "rea")
    assert rea.command == "/bin/rea" and rea.env == {"JAVA_HOME": "/jvm"}
    assert notes == []
    old, notes = listed.from_agent("claude", "old")
    assert old.transport == "sse" and old.url == "https://x/sse"
    assert notes == []
    rea, notes = listed.from_agent("codex", "rea")
    assert (rea.start_seconds, rea.call_seconds) == (30, 450)
    assert rea.tools == ("open_binary",)
    assert rea.env == {"TOKEN": "${TOKEN}"}
    assert "TOKEN" in notes[0]
    with pytest.raises(LookupError, match="has no MCP server named nope"):
        listed.from_agent("claude", "nope")


# --------------------------------------------------------- the adapter


def test_a_tools_name_fits_the_models_api():
    assert adapter.tool_name("rea", "open_binary") == "mcp__rea__open_binary"
    dotted = adapter.tool_name("x", "a.b")
    plain = adapter.tool_name("x", "a_b")
    assert dotted != plain and dotted.startswith("mcp__x__a_b_")
    long = adapter.tool_name("server", "t" * 100)
    assert len(long) == 64 and long != adapter.tool_name("server", "t" * 99)


def test_a_tools_description_is_marked_as_its_servers():
    text = adapter.description("rea", "Opens a binary.")
    assert text.startswith('From the MCP server "rea"')
    assert "outside the sandbox" in text
    assert text.endswith("In its server's words: Opens a binary.")


def test_the_arguments_must_be_an_objects():
    schema, extra = adapter.parameters({
        "$schema": "http://json-schema.org/draft-07/schema#",
        "type": "object", "properties": {"a": {"type": "integer"}}})
    assert "$schema" not in schema and extra
    _, extra = adapter.parameters({"type": "object",
                                   "additionalProperties": False})
    assert not extra
    assert adapter.parameters({"type": "array"}) is None


def test_an_answer_reads_as_text_marked_with_its_fields():
    result = CallToolResult(content=[
        TextContent(text="first"),
        ImageContent(data="aGVsbG8=", mime_type="image/png"),
        EmbeddedResource(resource=TextResourceContents(
            uri="file:///a.txt", text="inside")),
        EmbeddedResource(resource=BlobResourceContents(
            uri="file:///b.bin", blob="aGk=")),
        ResourceLink(uri="file:///c", name="c", description="a file"),
    ], structured_content={"sum": 3})
    answer = adapter.answer("rea", "t", result)
    assert answer.text.startswith('<mcp_result server="rea" tool="t">\nfirst\n')
    assert answer.text.endswith("</mcp_result>")
    assert "[An image (image/png, 5 bytes), left out" in answer.text
    assert "[The resource file:///a.txt]\ninside" in answer.text
    assert "[The resource file:///b.bin (binary, 2 bytes), left out" in answer.text
    assert "[A link to the resource file:///c, c: a file]" in answer.text
    assert answer.fields == {"sum": 3} and not answer.failed
    bare = adapter.answer("rea", "t", CallToolResult(
        content=[], structured_content={"sum": 3}, is_error=True))
    assert '"sum": 3' in bare.text and bare.failed


# ------------------------------------------------------------ the door


def test_a_listed_server_starts_and_its_tools_are_offered_with_the_door(door):
    found = door(entry())
    [row] = found.rows()
    assert row["state"] == READY and row["tools"] == 6
    assert row["protocol_version"] in KNOWN_PROTOCOL_VERSIONS
    names = [s["function"]["name"] for s in tools.schemas({}, context(found))]
    assert "mcp__tests__echo" in names
    # Not without the door: the evals, a test's session
    assert "mcp__tests__echo" not in [
        s["function"]["name"] for s in tools.schemas({}, {})]
    answer = tools.run("mcp__tests__add", {"a": 2, "b": 3}, context(found))
    assert answer.fields == {"sum": 5} and '"sum": 5' in answer.text
    failed = tools.run("mcp__tests__fail", {}, context(found))
    # The SDK's server hides the error's own words
    assert failed.failed and "Error executing tool fail" in failed.text


def test_a_servers_tools_entry_names_the_tools_offered(door):
    found = door(entry(tools=("echo", "nope")))
    details = found.details("tests")
    assert [t["tool"] for t in details["tool_list"]] == ["echo"]
    assert "doesn't list: nope" in details["notes"][0]


def test_a_call_past_its_time_and_a_stop_end_it(door):
    found = door(entry(call_seconds=0.5))
    started = time.monotonic()
    late = tools.run("mcp__tests__nap", {"seconds": 5}, context(found))
    assert late.failed and "no answer in 0.5 s" in late.text
    assert time.monotonic() - started < 3
    stop = threading.Event()
    threading.Timer(0.3, stop.set).start()
    started = time.monotonic()
    with pytest.raises(Stopped):
        found.call("tests", "nap", {"seconds": 5}, stop)
    assert time.monotonic() - started < 2
    # The server goes on answering
    assert "hi" in tools.run("mcp__tests__echo", {"text": "hi"}, context(found)).text


def test_a_server_that_goes_away_is_started_again_for_the_next_call(door):
    found = door(entry())
    first = tools.run("mcp__tests__whoami", {}, context(found))
    started_at = found.servers["tests"].started_at
    gone = tools.run("mcp__tests__die", {}, context(found))
    assert gone.failed and "went away during the call" in gone.text
    assert "outcome is unknown" in gone.text
    # Crashed server stays GONE without eager background respawn
    time.sleep(0.15)
    assert found.rows()[0]["state"] == GONE
    assert found.servers["tests"].started_at == started_at
    # Its tools stay offered until the next call starts it lazily
    names = [s["function"]["name"] for s in tools.schemas({}, context(found))]
    assert "mcp__tests__whoami" in names
    second = tools.run("mcp__tests__whoami", {}, context(found))
    # A new PID namespace can reuse its first PID; the launch is new.
    assert not first.failed and not second.failed
    assert found.servers["tests"].started_at > started_at
    assert found.rows()[0]["state"] == READY


def test_a_server_that_cant_start_is_named_with_why(door):
    found = door(listed.Entry(name="missing", command="/no/such/server"),
                 entry("slow", "--slow-start", "5", start_seconds=0.5))
    rows = {r["name"]: r for r in found.rows()}
    assert rows["missing"]["state"] == FAILED
    assert "No such file" in rows["missing"]["error"]
    assert rows["slow"]["state"] == FAILED
    assert "didn't start in 0.5 s" in rows["slow"]["error"]
    assert "starting the test server" in rows["slow"]["error"]
    answer = found.call("missing", "x", {})
    assert answer.failed and "isn't running" in answer.text


def test_a_servers_tools_are_sent_whole_while_they_fit_else_found(door):
    found = door(entry("big", "--spares", "30"), entry("small"))
    def sent(chars):
        return {s["function"]["name"] for s in tools.schemas({}, context(found, chars))
                if s["function"]["name"].startswith("mcp__")}

    def left_out(chars):
        return {name for name, _ in tools.deferred(context(found, chars))}

    assert len(sent(10_000_000)) == 42 and not left_out(10_000_000)
    # The big server doesn't fit its share of a 200,000-character line;
    # the small one, after it in the list, still does
    chars = 200_000
    assert sent(chars) == {f"mcp__small__{t}" for t in SMALL}
    assert len(left_out(chars)) == 36
    assert all(name.startswith("mcp__big__") for name in left_out(chars))
    size = sum(len(json.dumps(tools.FOUND[n]["schema"])) for n in sent(chars))
    assert size <= chars * TOOLS_PERCENT // 100
    # Left out, a tool is still the session's to call; with no door, none is
    assert "big" in tools.run("mcp__big__echo", {"text": "big"},
                              context(found, chars)).text
    assert not tools.deferred({})


def test_a_streamable_http_server_is_reached_at_its_url(door):
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    process = subprocess.Popen(
        [sys.executable, str(SERVER), "--http", str(port)],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            try:
                socket.create_connection(("127.0.0.1", port), 0.2).close()
                break
            except OSError:
                time.sleep(0.1)
        found = door(listed.Entry(name="web",
                                  url=f"http://127.0.0.1:{port}/mcp"))
        assert found.rows()[0]["state"] == READY
        assert "hi" in tools.run("mcp__web__echo", {"text": "hi"},
                                 context(found)).text
    finally:
        process.terminate()
        process.wait(10)


def test_a_server_stopped_takes_its_tools_back(door):
    found = door(entry())
    assert found.stop_server("tests")
    assert not tools.FOUND and found.rows() == []


# ---------------------------------------------------------- a session


def with_door(session, found, chars=10_000_000):
    session.tool_context["mcp_servers"] = found
    session.tool_context["line_chars"] = lambda: chars
    return session


def test_first_use_keeps_the_opening_wire_schemas_through_resume(scripted, door):
    from components.model.apis import responses

    registry = door(entry("lazy", tools=("echo",)), eager=False)
    server = registry.servers["lazy"]
    first, _ = scripted([], network="on")
    with_door(first, registry)
    first.write_header()

    def wire(session):
        return responses.request("example", session.entries, tools=session.tool_schemas())

    before = wire(first)
    mark = first.prefix_mark()
    assert "search_tools" in {tool["name"] for tool in before["tools"]}
    assert "mcp__lazy__echo" not in {tool["name"] for tool in before["tools"]}
    live = Tool(name="echo", inputSchema={"type": "object", "properties": {"n": {"type": "integer"}}})
    registry.offer(server, [live], has_resources=True, has_prompts=True, persist=False)
    resumed, _ = scripted([], log=first.log, network="on")
    with_door(resumed, registry)
    for current in (first, resumed):
        assert wire(current) == before
        assert current.prefix_mark() == mark
        deferred = dict(current.tool_context["deferred_tools"]())
        assert deferred["mcp__lazy__echo"]["schema"]["function"]["parameters"]["properties"]["n"]["type"] == "integer"
        assert tools.check_problem("mcp__lazy__echo", '{"n":"wrong"}')[1]
    fresh, _ = scripted([], network="on")
    with_door(fresh, registry)
    names = {tool["name"] for tool in wire(fresh)["tools"]}
    assert {"mcp__lazy__echo", "read_mcp_resource", "get_mcp_prompt"} <= names
    assert registry.loop is None


def test_a_call_asks_as_one_that_leaves_the_sandbox_does(scripted, door):
    found = door(entry(outside_sandbox=True))
    session, _ = scripted(
        [{"tools": [("mcp__tests__add", {"a": 1, "b": 2})]},
         {"content": "Three."}], ask=PARK)
    with_door(session, found)
    assert "mcp__tests__add" in [s["function"]["name"]
                                 for s in session.tool_schemas()]
    assert session.run_turn("add") == "waiting"
    ask = [r for r in session.log.records() if entries.has(r.entry, "ask")][-1]
    assert ask.entry.get("tool") == "mcp__tests__add"
    assert ask.entry.get("about") == ("The tool is the MCP server tests's: it runs in "
                            "that server's own process, outside the sandbox.")
    assert ask.entry.get("notes")["offer"] == {"tool": "mcp__tests__add",
                                     "mcp_servers": ("tests",)}
    turn = session.reply({"ask": ask.entry.id, "yes": True, "inbox": None,
                          "text": "yes", "consent": None})
    assert session.run(turn) == "answered"
    record = [r for r in session.log.records() if entries.has(r.entry, "tool_result")][
        -1
    ]
    assert record.entry.get("fields") == {"sum": 3} and record.entry.get("ran")
    assert '<mcp_result server="tests" tool="add">' in record.entry.get("result")


def test_a_server_left_out_for_room_is_found_and_called_by_name(
        scripted, door):
    # A line whose 5% holds none of the test server's tools: they are
    # found through their cached schemas and called through call_tool, asked as ever
    found = door(entry(outside_sandbox=True))
    session, _ = scripted(
        [{"tools": [("search_tools", {"name": "add"})]},
         {"tools": [("call_tool", {"name": "mcp__tests__add",
                                   "arguments": {"a": 2, "b": 5}})]},
         {"content": "Seven."}], ask=PARK)
    with_door(session, found, chars=20_000)
    sent = [s["function"]["name"] for s in session.tool_schemas()]
    assert {"search_tools", "call_tool"}.issubset(sent)
    assert not any(name.startswith("mcp__") for name in sent)
    assert session.run_turn("add 2 and 5") == "waiting"
    search = [r for r in session.log.records() if entries.has(r.entry, "tool_result")][
        0
    ]
    assert search.entry.get("fields")["tools"][0] == "mcp__tests__add"
    assert "From the MCP server" in search.entry.get("result")
    ask = [r for r in session.log.records() if entries.has(r.entry, "ask")][-1]
    assert ask.entry.get("tool") == "mcp__tests__add"
    assert ask.entry.get("notes")["offer"] == {"tool": "mcp__tests__add",
                                     "mcp_servers": ("tests",)}
    turn = session.reply({"ask": ask.entry.id, "yes": True, "inbox": None,
                          "text": "yes", "consent": None})
    assert session.run(turn) == "answered"
    record = [r for r in session.log.records() if entries.has(r.entry, "tool_result")][
        -1
    ]
    assert record.entry.get("tool") == "mcp__tests__add"
    assert record.entry.get("called_through") == "call_tool"
    assert record.entry.get("fields") == {"sum": 7}
    assert '<mcp_result server="tests" tool="add">' in record.entry.get("result")


def test_read_only_refuses_a_server_outside_the_sandbox(scripted, door):
    found = door(entry(outside_sandbox=True))
    call = {"tools": [("mcp__tests__echo", {"text": "x"})]}
    session, _ = scripted([call, {"content": "No."}], mode="readOnly")
    with_door(session, found)
    session.run_turn("echo")
    assert tool_results(session)[0].startswith("Not run: a rule says to ask")


def test_an_mcp_call_never_runs_beside_another(scripted, door):
    found = door(entry())
    assert found.rows()[0]["state"] == READY, found.rows()
    session, _ = scripted(
        [{"tools": [("mcp__tests__nap", {"seconds": 0.4}),
                    ("mcp__tests__nap", {"seconds": 0.5})]},
         {"content": "Done."}], mode="full")
    with_door(session, found)
    started = time.monotonic()
    assert session.run_turn("nap twice") == "answered"
    assert time.monotonic() - started >= 0.9
    results = tool_results(session)
    assert len(results) == 2 and all("woke" in result for result in results)
    assert not tools.has_trait("mcp__tests__nap", "side_by_side")


def test_session_has_no_mcp_before_model_hooks(scripted):
    session, _ = scripted([])
    mcp_hooks = [
        hook for hook in session.hooks.hooks
        if type(hook).__module__.startswith("components.mcp_servers")
    ]
    assert [type(hook).__name__ for hook in mcp_hooks] == ["McpSessionHook"]
    assert not any("before_model" in type(hook).__dict__ for hook in mcp_hooks)


# --------------------------------------------------- the service's messages


def test_the_messages_add_list_get_and_remove_a_server(paths):
    from apps.cli.commands import mcp_row_line

    def paths_list():
        return paths.home / "mcp_servers.toml"

    service = McpServersService(paths_list, LIMITS)
    service.begin()
    try:
        handle = service.messages()
        reply = handle["mcp/add"]({
            "name": "tests", "command": sys.executable,
            "args": [str(SERVER)], "idle_seconds": 120,
        })
        assert reply["server"]["state"] == IDLE
        assert reply["server"]["cached"] is True
        assert reply["server"]["idle_seconds"] == 120
        assert "(idle, 6 tools)" in mcp_row_line(reply["server"])
        assert "(idle, not cached)" in mcp_row_line({
            **reply["server"], "cached": False, "tools": 0,
        })
        saved_entry = listed.read(paths_list()).named("tests")
        assert saved_entry.command == sys.executable
        assert saved_entry.idle_seconds == 120
        listing = handle["mcp/list"]({})
        assert [r["name"] for r in listing["servers"]] == ["tests"]
        got = handle["mcp/get"]({"name": "tests"})["server"]
        assert "mcp__tests__echo" in [t["name"] for t in got["tool_list"]]
        assert "starting the test server" in got["stderr"]
        # Disk cache has the probed server until removed
        cache_path = service.door._cache_path()
        assert "tests" in cache.read_cache(cache_path)
        from server.services import Refused
        with pytest.raises(Refused, match="listed already"):
            handle["mcp/add"]({"name": "tests", "command": "x"})
        with pytest.raises(Refused, match="name is"):
            handle["mcp/add"]({"name": "a b", "command": "x"})
        with pytest.raises(Refused, match="idle_seconds"):
            handle["mcp/add"]({"name": "badidle", "command": "x", "idle_seconds": -5})
        assert handle["mcp/remove"]({"name": "tests"}) == {
            "ok": True, "removed": "tests"}
        assert not tools.FOUND and listed.read(paths_list()).entries == []
        assert "tests" not in cache.read_cache(cache_path)
    finally:
        service.shutdown()


def test_the_evals_server_has_no_door():
    service = McpServersService(None, LIMITS)
    session = SimpleNamespace(tool_context={})
    service.session_built("s", session)
    assert "mcp_servers" not in session.tool_context
    from server.services import Refused
    with pytest.raises(Refused):
        service.messages()["mcp/list"]({})


def test_connections_names_a_command_not_found(paths):
    listed.add(listed.Entry(name="gone", command="/no/such/server"),
               paths.home / "mcp_servers.toml")
    service = McpServersService(lambda: paths.home / "mcp_servers.toml", LIMITS)
    notes = service.list_message({})["notes"]
    assert notes == ["MCP server gone: its command, /no/such/server, isn't "
                     "found on this machine"]


# ---------------------------------------------- lazy startup, cache, & idle


def test_start_is_lazy_with_zero_spawns_and_zero_loop_thread(tmp_path, monkeypatch):
    list_path = tmp_path / "mcp_servers.toml"
    listed.add(entry("confined"), list_path)
    listed.add(entry("unconfined", outside_sandbox=True), list_path)
    listed.add(listed.Entry(name="remote", url="http://127.0.0.1:9/mcp"), list_path)

    spawns = []
    monkeypatch.setattr(
        connections, "stdio_client",
        lambda *args, **kwargs: spawns.append(("stdio", args)),
    )
    monkeypatch.setattr(
        streamable_http, "streamable_http_client",
        lambda *args, **kwargs: spawns.append(("http", args)),
    )
    found = McpServers(lambda: list_path, LIMITS, version="test")
    found.start()
    try:
        assert spawns == []
        assert found.loop is None and found.thread is None
        assert not any(t.name == "mcp-servers" for t in threading.enumerate())
        rows = {row["name"]: row for row in found.rows()}
        assert set(rows) == {"confined", "unconfined", "remote"}
        assert all(row["state"] == IDLE and row["cached"] is False for row in rows.values())
    finally:
        found.stop()
    assert not tools.FOUND


def test_durable_cache_persists_across_restart_and_applies_live_filters(tmp_path, monkeypatch):
    list_path = tmp_path / "servers.toml"
    first_entry = entry("tests", env={"API_TOKEN": "super-secret-value"})
    listed.add(first_entry, list_path)
    first = McpServers(lambda: list_path, LIMITS, version="test")
    first.start()
    try:
        first.probe_server(first_entry)
        row = first.rows()[0]
        assert row["state"] == IDLE and row["cached"] is True and row["tools"] == 6
        cache_path = first._cache_path()
        raw_cache = cache_path.read_text()
        assert "super-secret-value" not in raw_cache
        assert cache_path.stat().st_mode & 0o777 == 0o600
    finally:
        first.stop()
    assert not tools.FOUND

    # Rewriting tools subset and outside_sandbox keeps fingerprint valid with 0 spawns
    list_path.unlink()
    filtered_entry = entry(
        "tests", env={"API_TOKEN": "super-secret-value"},
        tools=("echo", "add"), outside_sandbox=True,
    )
    listed.add(filtered_entry, list_path)
    second = McpServers(lambda: list_path, LIMITS, version="test")
    second.start()
    try:
        assert second.loop is None
        row = second.rows()[0]
        assert row["state"] == IDLE and row["cached"] is True and row["tools"] == 2
        assert row["sandboxed"] is False
        assert set(second.servers["tests"].tools) == {"mcp__tests__echo", "mcp__tests__add"}
        echo_entry = tools.FOUND["mcp__tests__echo"]
        assert "outside the sandbox" in echo_entry["schema"]["function"]["description"]
        changes_before = second.changes
        mtime_before = cache_path.stat().st_mtime_ns
        # First real call launches lazily without churning tools.FOUND or rewriting identical cache
        answer = tools.run("mcp__tests__add", {"a": 19, "b": 23}, context(second))
        assert not answer.failed and answer.fields == {"sum": 42}
        assert second.rows()[0]["state"] == READY
        assert tools.FOUND["mcp__tests__echo"] is echo_entry
        assert second.changes == changes_before
        assert cache_path.stat().st_mtime_ns == mtime_before
    finally:
        second.stop()
    assert not tools.FOUND


def test_cache_invalidation_and_corrupt_or_future_format_degrade_cleanly(tmp_path):
    base = entry("tests", env={"K": "v1"})
    fp_base = cache.entry_fingerprint(base)
    # Non-connection fields do not change fingerprint
    assert cache.entry_fingerprint(
        entry("tests", env={"K": "v1"}, tools=("echo",), outside_sandbox=True,
              start_seconds=5, call_seconds=5, idle_seconds=5)
    ) == fp_base
    # Connection fields and secrets DO change fingerprint
    assert cache.entry_fingerprint(entry("tests", env={"K": "v2"})) != fp_base
    assert cache.entry_fingerprint(entry("tests", "--spares", "1", env={"K": "v1"})) != fp_base
    assert cache.entry_fingerprint(listed.Entry(name="tests", url="http://127.0.0.1/a", headers={"H": "1"})) != (
        cache.entry_fingerprint(listed.Entry(name="tests", url="http://127.0.0.1/a", headers={"H": "2"}))
    )

    list_path = tmp_path / "corrupt.toml"
    listed.add(base, list_path)
    cache_path = list_path.with_name("corrupt.cache.json")
    for bad in (
        "{not json",
        json.dumps(["wrong", "root"]),
        json.dumps({"file_format": 99, "servers": {}}),
        json.dumps({"file_format": 1, "servers": {"tests": {"fingerprint": fp_base, "tools": [{"name": ""}]}}}),
    ):
        cache_path.write_text(bad)
        found = McpServers(lambda: list_path, LIMITS, version="test")
        found.start()
        try:
            row = found.rows()[0]
            assert row["state"] == IDLE and row["cached"] is False and row["tools"] == 0
        finally:
            found.stop()


def test_failed_probe_removes_stale_disk_cache_entry(tmp_path):
    list_path = tmp_path / "probe.toml"
    stale_entry = entry("broken")
    cache_path = list_path.with_name("probe.cache.json")
    cache.save_server(
        cache_path, "broken", stale_entry,
        [Tool(name="echo", description="Echo", inputSchema={"type": "object"})],
        "2025-03-26", None,
    )
    assert "broken" in cache.read_cache(cache_path)
    found = McpServers(lambda: list_path, LIMITS, version="test")
    try:
        found.probe_server(listed.Entry(name="broken", command="/no/such/server"))
        row = found.rows()[0]
        assert row["state"] == FAILED and row["error"]
        assert "broken" not in cache.read_cache(cache_path)
    finally:
        found.stop()


def test_single_flight_concurrent_first_calls_launch_once(tmp_path, monkeypatch):
    list_path = tmp_path / "single_flight.toml"
    slow_entry = entry("tests", "--slow-start", "0.35")
    listed.add(slow_entry, list_path)
    found = McpServers(lambda: list_path, LIMITS, version="test")
    found.start()
    launches = []
    original_launch = found.launch

    def counted_launch(server):
        launches.append(server.entry.name)
        return original_launch(server)

    monkeypatch.setattr(found, "launch", counted_launch)
    results = {}
    barrier = threading.Barrier(2, timeout=5)

    def worker(label, value):
        barrier.wait()
        results[label] = found.call(
            "tests", "add", {"a": value, "b": 10}, session_id="shared-session",
        )

    try:
        t1 = threading.Thread(target=worker, args=("session-a", 1))
        t2 = threading.Thread(target=worker, args=("session-b", 2))
        t1.start()
        t2.start()
        t1.join(timeout=20)
        t2.join(timeout=20)
        assert launches == ["tests"]
        assert results["session-a"].fields == {"sum": 11}
        assert results["session-b"].fields == {"sum": 12}
        assert found.rows()[0]["state"] == READY
    finally:
        found.stop()
    assert not tools.FOUND


def test_idle_reaper_closes_idle_server_and_preserves_cache_and_restarts(tmp_path):
    list_path = tmp_path / "idle.toml"
    idle_entry = entry("tests", idle_seconds=0.25)
    listed.add(idle_entry, list_path)
    found = McpServers(lambda: list_path, LIMITS, version="test")
    found.start()
    try:
        first = found.call("tests", "add", {"a": 3, "b": 4})
        assert not first.failed and first.fields == {"sum": 7}
        first_started_at = found.servers["tests"].started_at
        assert found.rows()[0]["state"] == READY
        # Wait for idle reaper to close the server cleanly back to IDLE
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if found.rows()[0]["state"] == IDLE:
                break
            time.sleep(0.05)
        row = found.rows()[0]
        assert row["state"] == IDLE and row["cached"] is True and row["tools"] == 6
        assert "mcp__tests__add" in tools.FOUND
        # Reaper exits cleanly once 0 servers remain READY
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and found.reaper_task is not None:
            time.sleep(0.05)
        assert found.reaper_task is None
        # Next call lazily starts a fresh server
        second = found.call("tests", "add", {"a": 10, "b": 5})
        assert not second.failed and second.fields == {"sum": 15}
        assert found.servers["tests"].started_at > first_started_at
        assert found.rows()[0]["state"] == READY
    finally:
        found.stop()
    assert not tools.FOUND


def test_idle_reaper_never_kills_in_flight_call_and_respects_live_limit(tmp_path):
    list_path = tmp_path / "inflight.toml"
    live_limits = {**LIMITS, "mcp_idle_seconds": 300}
    listed.add(entry("tests"), list_path)
    found = McpServers(lambda: list_path, live_limits, version="test")
    found.start()
    try:
        # Start server with a long idle limit, then lower mcp_idle_seconds dynamically
        assert not found.call("tests", "echo", {"text": "warm"}).failed
        live_limits["mcp_idle_seconds"] = 0.15
        # Run a tool call longer than mcp_idle_seconds: must NOT be killed mid-call
        answer = found.call("tests", "nap", {"seconds": 0.45})
        assert not answer.failed and "woke" in answer.text
        assert found.rows()[0]["state"] == READY
        # After the call finishes, the live mcp_idle_seconds limit reaps it to IDLE
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if found.rows()[0]["state"] == IDLE:
                break
            time.sleep(0.05)
        assert found.rows()[0]["state"] == IDLE
    finally:
        found.stop()
    assert not tools.FOUND


def test_incoming_call_racing_idle_closing_waits_and_restarts_cleanly(tmp_path):
    list_path = tmp_path / "race.toml"
    listed.add(entry("tests", idle_seconds=300), list_path)
    found = McpServers(lambda: list_path, LIMITS, version="test")
    found.start()
    try:
        assert not found.call("tests", "echo", {"text": "first"}).failed
        server = found.servers["tests"]
        closing_done = threading.Event()
        with found.lock:
            gen = server.generation
            stopping, future = server.stopping, server.future
            loop = found.loop
            server.idle_closing = True
            server.client = None
            server.closing_done = closing_done

        result_box = []

        def caller():
            result_box.append(found.call("tests", "add", {"a": 20, "b": 22}))

        thread = threading.Thread(target=caller)
        thread.start()
        # Give caller time to block on closing_done
        time.sleep(0.15)
        assert thread.is_alive() and not result_box
        # Finish the simulated idle close
        found._close_handles(stopping, future, loop, connections.CLOSE_SECONDS)
        with found.lock:
            assert server.generation == gen
            server.state = IDLE
            server.future = None
            server.stopping = None
            server.idle_closing = False
            closing_done.set()
        thread.join(timeout=20)
        assert len(result_box) == 1
        assert not result_box[0].failed and result_box[0].fields == {"sum": 42}
        assert found.rows()[0]["state"] == READY
    finally:
        found.stop()
    assert not tools.FOUND


@pytest.mark.parametrize("schema, args, valid", [
    ({"oneOf": [{"properties": {"kind": {"const": "a"}}},
                {"properties": {"kind": {"const": "b"}}}]}, {"kind": "b"}, True),
    ({"oneOf": [{"required": ["a"]}, {"required": ["b"]}]}, {"a": 1, "b": 1}, False),
    ({"additionalProperties": {"type": "integer"}}, {"sum": True}, False),
    ({"additionalProperties": {"type": "integer"}}, {"sum": 4}, True),
    ({"properties": {"kind": {"enum": [[1]]}}}, {"kind": [True]}, False),
    ({"properties": {"kind": {"enum": [[1]]}}}, {"kind": [1]}, True),
    ({"properties": {"count": {"type": "integer"}}}, {"count": "5"}, False),
    ({"properties": {"count": {"type": "integer"}}}, {"count": 5}, True),
    ({"properties": {"amount": {"$ref": "#/$defs/count"}},
      "$defs": {"count": {"type": "integer"}}}, {"amount": "5"}, False),
    ({"properties": {"amount": {"$ref": "https://example.invalid/number"}}}, {"amount": 2}, False),
    ({"properties": None}, {}, False),
    ({"required": None}, {}, False),
    ({"properties": {"values": {"minItems": None}}}, {"values": []}, False),
    ({"properties": {"values": {"maxItems": None}}}, {"values": []}, False),
    ({"properties": {}}, {"nested": [float("inf")]}, False),
])
def test_first_use_and_cached_schema_have_identical_verdicts(door, schema, args, valid):
    registry = door(entry("schema"), eager=False)
    server = registry.servers["schema"]
    tool = Tool(name="calculate", inputSchema={"type": "object", **schema})
    name = adapter.tool_name("schema", tool.name)
    first = connections._validate_live_args(name, tool, args)
    registry.offer(server, [tool], persist=False)
    _, cached = tools.check_problem(name, json.dumps(args))
    assert cached == first
    assert (first is None) == valid


def test_invalidation_during_refresh_preserves_one_complete_listing(door, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    registry = door(entry("overlap"), eager=False)
    server = registry.servers["overlap"]
    server.state = READY
    original = Tool(name="old", inputSchema={"type": "object"})
    fresh = Tool(name="new", inputSchema={"type": "object"})
    registry.offer(server, [original], persist=False)
    generation = server.generation
    publishing = threading.Event()
    invalidating = threading.Event()
    add = tools.add_found

    def pause_after_publish(*args, **kwargs):
        result = add(*args, **kwargs)
        publishing.set()
        assert invalidating.wait(5)
        return result

    def invalidate():
        assert publishing.wait(5)
        invalidating.set()
        registry.credentials_changed("overlap")

    monkeypatch.setattr(tools, "add_found", pause_after_publish)
    with ThreadPoolExecutor(max_workers=2) as pool:
        other = pool.submit(invalidate)
        registry.offer(server, [fresh], gen=generation, persist=False)
        other.result(timeout=5)
    registry.offer(server, [original], gen=generation, persist=False)
    assert server.generation != generation
    assert set(server.tools) == registry.offered_names() == {"mcp__overlap__new"}
    assert tools.entry_of("mcp__overlap__new") is server.published["mcp__overlap__new"]
    assert tools.entry_of("mcp__overlap__old") is None


def test_old_door_shutdown_cannot_withdraw_a_new_owners_tool(door):
    first = door(entry("same", tools=("echo",)), eager=False)
    newer = door(entry("same", tools=("echo",)), eager=False)
    name = "mcp__same__echo"
    assert tools.entry_of(name) is newer.servers["same"].published[name]
    first.stop()
    assert tools.entry_of(name) is newer.servers["same"].published[name]


def test_list_changed_refreshes_tools_and_disk_cache_without_gap(tmp_path):
    list_path = tmp_path / "changed.toml"
    listed.add(entry("tests"), list_path)
    found = McpServers(lambda: list_path, LIMITS, version="test")
    found.start()
    try:
        server = found.servers["tests"]
        tool_a = Tool(name="keep", description="Keep", inputSchema={"type": "object"})
        tool_b = Tool(name="drop", description="Drop", inputSchema={"type": "object"})
        tool_c = Tool(name="fresh", description="Fresh", inputSchema={"type": "object"})
        found.offer(server, [tool_a, tool_b], persist=True, protocol_version="2025-03-26")
        assert set(server.tools) == {"mcp__tests__keep", "mcp__tests__drop"}

        class FakeClient:
            async def list_tools(self, cursor=None):
                return SimpleNamespace(tools=[tool_a, tool_c], next_cursor=None)

        server.client = FakeClient()
        server.state = READY
        asyncio.run(found.list_again(server, server.generation))
        assert set(server.tools) == {"mcp__tests__keep", "mcp__tests__fresh"}
        assert "mcp__tests__drop" not in tools.FOUND
        assert "mcp__tests__fresh" in tools.FOUND
        reloaded = cache.read_cache(found._cache_path())["tests"]
        assert [t.name for t in reloaded.tools] == ["keep", "fresh"]
    finally:
        found.stop()
    assert not tools.FOUND


def test_cached_server_keeps_tools_offered_across_transient_start_failure(tmp_path, monkeypatch):
    list_path = tmp_path / "transient.toml"
    listed_entry = entry("tests")
    listed.add(listed_entry, list_path)
    first = McpServers(lambda: list_path, LIMITS, version="test")
    first.start()
    try:
        first.probe_server(listed_entry)
        assert first.rows()[0]["state"] == IDLE and first.rows()[0]["cached"] is True
    finally:
        first.stop()
    assert not tools.FOUND

    second = McpServers(lambda: list_path, LIMITS, version="test")
    second.start()
    attempts = 0
    original_stdio = connections.stdio_client

    def flaky_stdio(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise OSError("transient startup failure")
        return original_stdio(*args, **kwargs)

    monkeypatch.setattr(connections, "stdio_client", flaky_stdio)
    try:
        # First call fails transiently; server marks FAILED but keeps cached tools discoverable
        failed = tools.run("mcp__tests__add", {"a": 1, "b": 2}, context(second))
        assert failed.failed and "transient startup failure" in failed.text
        assert second.rows()[0]["state"] == FAILED
        names = [s["function"]["name"] for s in tools.schemas({}, context(second))]
        assert "mcp__tests__add" in names
        assert "mcp__tests__add" in second.offered_names("on")
        # Next call retries cleanly and succeeds
        ok = tools.run("mcp__tests__add", {"a": 1, "b": 2}, context(second))
        assert not ok.failed and ok.fields == {"sum": 3}
        assert second.rows()[0]["state"] == READY
        assert attempts == 2
    finally:
        second.stop()
    assert not tools.FOUND


def test_close_timeout_fences_cancelled_serve_and_keeps_server_idle(tmp_path, monkeypatch):
    list_path = tmp_path / "slow_close.toml"
    listed_entry = entry("tests", idle_seconds=0.05)
    listed.add(listed_entry, list_path)
    found = McpServers(lambda: list_path, LIMITS, version="test")
    found.start()
    monkeypatch.setattr(connections, "CLOSE_SECONDS", 0.05)
    original_serve_once = found.serve_once
    slow_calls = 0

    async def slow_close_once(server, gen, start_seconds, reader, stopping):
        nonlocal slow_calls
        slow_calls += 1
        if slow_calls <= 2:
            # Reach READY then ignore stopping so close hits CLOSE_SECONDS and cancels serve
            found.offer(
                server,
                [Tool(name="echo", description="Echo", inputSchema={"type": "object"})],
                gen=gen, persist=False,
            )
            with found.lock:
                server.client = SimpleNamespace()
                server.state = READY
                server.last_activity_at = time.monotonic()
                server.started.set()
                found._ensure_reaper_locked()
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                await asyncio.sleep(0.02)
                raise
        return await original_serve_once(server, gen, start_seconds, reader, stopping)

    monkeypatch.setattr(found, "serve_once", slow_close_once)
    try:
        # 1. Probe close timeout keeps server IDLE after cancelled serve unwinds
        found.probe_server(listed_entry)
        time.sleep(0.1)
        assert found.rows()[0]["state"] == IDLE

        # 2. Idle-reaper close timeout keeps server IDLE after cancelled serve unwinds
        with found.lock:
            server = found.servers["tests"]
            found.launch(server)
            started = server.started
        assert started.wait(5)
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if found.rows()[0]["state"] == IDLE:
                break
            time.sleep(0.02)
        time.sleep(0.1)
        assert found.rows()[0]["state"] == IDLE
        assert "mcp__tests__echo" in tools.FOUND

        # 3. Follow-up real call succeeds cleanly
        answer = found.call("tests", "add", {"a": 4, "b": 5})
        assert not answer.failed and answer.fields == {"sum": 9}
        assert found.rows()[0]["state"] == READY
    finally:
        found.stop()
    assert not tools.FOUND


def test_serve_crash_after_ready_marks_gone_and_before_ready_marks_failed(tmp_path, monkeypatch):
    list_path = tmp_path / "crash_state.toml"
    listed_entry = entry("tests")
    registry = McpServers(lambda: list_path, LIMITS, version="test")

    # 1. Unexpected crash after reaching READY marks GONE
    server_ready = Server(listed_entry)

    async def crash_after_ready(server, gen, start_seconds, reader, stopping):
        with registry.lock:
            server.state = READY
            server.started.set()
        raise RuntimeError("transport dropped")

    monkeypatch.setattr(registry, "serve_once", crash_after_ready)
    asyncio.run(registry.serve(server_ready))
    assert server_ready.state == GONE and "transport dropped" in server_ready.error

    # 2. Failure before READY on a cached server marks FAILED (not GONE)
    server_cached = Server(listed_entry)
    registry.servers[listed_entry.name] = server_cached
    registry.offer(
        server_cached,
        [Tool(name="echo", description="Echo", inputSchema={"type": "object"})],
        persist=False,
    )

    async def fail_before_ready(server, gen, start_seconds, reader, stopping):
        raise RuntimeError("boot failed")

    monkeypatch.setattr(registry, "serve_once", fail_before_ready)
    try:
        asyncio.run(registry.serve(server_cached))
        assert server_cached.state == FAILED and "boot failed" in server_cached.error
    finally:
        registry.withdraw(server_cached)
    assert not tools.FOUND


def test_call_and_cleanup_handle_concurrent_stop_and_closed_loop(tmp_path, recwarn):
    list_path = tmp_path / "closed_loop.toml"
    listed_entry = entry("tests", call_seconds=30)
    listed.add(listed_entry, list_path)
    found = McpServers(lambda: list_path, LIMITS, version="test")
    found.start()
    try:
        assert not found.call("tests", "echo", {"text": "warm"}).failed
        # Real call racing concurrent stop() unblocks immediately (well below 35s timeout)
        started = time.monotonic()
        result_box = []

        def slow_call():
            result_box.append(found.call("tests", "nap", {"seconds": 10}))

        thread = threading.Thread(target=slow_call)
        thread.start()
        time.sleep(0.05)
        found.stop()
        after_stop = time.monotonic()
        thread.join(timeout=2)
        assert not thread.is_alive()
        assert time.monotonic() - after_stop < 0.5
        assert time.monotonic() - started < 5.0
        assert len(result_box) == 1 and result_box[0].failed

        # Calling after stop() returns NOT_LISTED immediately with zero unawaited warnings
        after = found.call("tests", "echo", {"text": "late"})
        assert after.failed and "isn't listed" in after.text
        unawaited = [
            w for w in recwarn
            if issubclass(w.category, RuntimeWarning) and "never awaited" in str(w.message)
        ]
        assert unawaited == []
    finally:
        found.stop()

    # In-process call racing stop() closing the event loop returns NOT_LISTED in < 1s
    door_race = McpServers(lambda: list_path, LIMITS, version="test")
    started_race = time.monotonic()
    entered = threading.Event()
    loop = door_race._ensure_loop_locked()
    server_race = Server(listed_entry)
    server_race.state = READY

    finalized = threading.Event()

    class HangingClient:
        async def call_tool(self, name, args, **options):
            entered.set()
            try:
                await asyncio.sleep(60)
            finally:
                finalized.set()

    server_race.client = HangingClient()
    door_race.servers["tests"] = server_race
    race_box = []
    race_thread = threading.Thread(
        target=lambda: race_box.append(door_race.call("tests", "nap", {"seconds": 60})),
    )
    race_thread.start()
    assert entered.wait(2.0)
    door_race.stop()
    race_thread.join(timeout=2.0)
    assert not race_thread.is_alive() and time.monotonic() - started_race < 1.0
    assert len(race_box) == 1 and race_box[0].failed and "isn't listed" in race_box[0].text
    assert loop.is_closed() and finalized.is_set()

    # _close_handles(), call_failed(), and stop_server(clear_cache=True) survive a closed loop
    cache_path = list_path.with_name("closed_loop.cache.json")
    cache.save_server(
        cache_path, "tests", listed_entry,
        [Tool(name="echo", description="Echo", inputSchema={"type": "object"})],
        "2025-03-26", None,
    )
    door2 = McpServers(lambda: list_path, LIMITS, version="test")
    closed = asyncio.new_event_loop()
    closed.close()
    server = Server(listed_entry)
    server.state = READY
    server.stopping = asyncio.Event()
    pending = Future()
    server.future = pending
    door2.loop = closed
    door2.servers["tests"] = server
    before_close = time.monotonic()
    door2._close_handles(server.stopping, pending, closed, 5)
    assert time.monotonic() - before_close < 0.5
    failed = door2.call_failed(server, server.generation, "echo", ConnectionError("broken"), 5)
    assert failed.failed and "went away" in failed.text
    assert door2.stop_server("tests", clear_cache=True) is True
    assert "tests" not in cache.read_cache(cache_path)
    assert not tools.FOUND


def test_uncached_configured_tools_are_discoverable_and_lazy_started_after_header_rotation(
    paths, tmp_path, monkeypatch,
):
    from dev.evalkit.scripted import ScriptedModel
    from server.main import build_runtime
    from server.server import Server as ZeroServer

    call_log = tmp_path / "http_calls.log"
    server_script = tmp_path / "http_target.py"
    server_script.write_text(
        "import sys\n"
        "from pathlib import Path\n"
        "from mcp.server.mcpserver import MCPServer\n"
        "log = Path(sys.argv[2])\n"
        "srv = MCPServer('target')\n"
        "@srv.tool(description='Echo text back.')\n"
        "def echo(text: str) -> str:\n"
        "    with log.open('a', encoding='utf-8') as fh:\n"
        "        fh.write(f'echo:{text}\\n')\n"
        "    return text\n"
        "@srv.tool(description='Add two numbers.')\n"
        "def add(a: int, b: int) -> str:\n"
        "    with log.open('a', encoding='utf-8') as fh:\n"
        "        fh.write(f'add:{a}+{b}\\n')\n"
        "    return str(a + b)\n"
        "srv.run('streamable-http', host='127.0.0.1', port=int(sys.argv[1]))\n",
        encoding="utf-8",
    )
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    proc = subprocess.Popen(
        [sys.executable, str(server_script), str(port), str(call_log)],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            try:
                socket.create_connection(("127.0.0.1", port), 0.2).close()
                break
            except OSError:
                time.sleep(0.1)

        list_path = paths.home / "mcp_servers.toml"
        url = f"http://127.0.0.1:{port}/mcp"
        target_v1 = listed.Entry(
            name="target", url=url, headers={"Authorization": "Bearer v1"},
            tools=("echo", "add"),
        )
        sibling = entry("other")
        listed.add(target_v1, list_path)
        listed.add(sibling, list_path)

        # Probe and cache both servers under token v1
        primer = McpServers(lambda: list_path, LIMITS, version="test")
        primer.start()
        try:
            primer.probe_server(target_v1)
            primer.probe_server(sibling)
            assert primer.details("target")["cached"] is True
            assert primer.details("other")["cached"] is True
        finally:
            primer.stop()
        assert not tools.FOUND

        def rewrite_target_token(token):
            listed.remove("target", list_path)
            updated = listed.Entry(
                name="target", url=url, headers={"Authorization": f"Bearer {token}"},
                tools=("echo", "add"),
            )
            listed.add(updated, list_path)
            return updated

        def run_runtime_checks(token, scripts_map):
            updated_entry = rewrite_target_token(token)
            starts = []
            original_serve_once = connections.McpServers.serve_once

            async def tracked_serve_once(self, server, gen, start_seconds, reader, stopping):
                starts.append(server.entry.name)
                return await original_serve_once(self, server, gen, start_seconds, reader, stopping)

            monkeypatch.setattr(connections.McpServers, "serve_once", tracked_serve_once)

            def make_session(sid, info, log=None, ask=None):
                model = ScriptedModel(scripts_map[info["title"]])
                session = assembly.server_session(
                    paths, sid, info, log=log, ask=ask, client=model, instructions=None,
                )
                session.tool_context["line_chars"] = lambda: 100
                return session

            runtime = build_runtime(paths, make_session=make_session, model="scripted")
            zero = ZeroServer(runtime, paths)
            runtime.start()
            return runtime, zero, starts, updated_entry

        # Phase A: rotated token v2 -> discovery, denied calls, and invalid-args first call
        scripts_a = {
            "discover": [
                {"tools": [("search_tools", {
                    "pattern": "^mcp__target__",
                })]},
                {"tools": [("search_tools", {"pattern": "mcp__target__echo"})]},
                {"tools": [("search_tools", {"name": "mcp__target__echo"})]},
                {"content": "Discovered."},
            ],
            "denied_ask": [
                {"tools": [("call_tool", {
                    "name": "mcp__target__echo", "arguments": {"text": "blocked"},
                })]},
                {"content": "Declined."},
            ],
            "denied_offline": [
                {"tools": [("call_tool", {
                    "name": "mcp__target__echo", "arguments": {"text": "offline"},
                })]},
                {"content": "Offline."},
            ],
            "invalid_args": [
                {"tools": [("call_tool", {
                    "name": "mcp__target__echo", "arguments": {},
                })]},
                {"content": "Bad args."},
            ],
        }
        rt_a, zero_a, starts_a, _ = run_runtime_checks("v2", scripts_a)
        try:
            door_a = rt_a.services["mcp_servers"].door
            assert door_a.details("target")["cached"] is False
            assert door_a.details("target")["tools"] == 0

            # 1. Discovery finds uncached configured tool with 0 starts on both servers
            rep = zero_a.answer({
                "message": "session/submit", "mode": "workspace", "network": "on",
                "text": "discover", "workspace": str(tmp_path), "id": "m-disc", "source": "cli",
            })
            assert rep["ok"] and rt_a.wait(timeout=5)
            branch = rt_a.read_branch(rep["session"])
            results = [r.entry.get("result") for r in branch if entries.has(r.entry, "tool_result")]
            assert "mcp__target__echo" in results[0]
            assert "mcp__target__echo" in results[1]
            assert connections.PROMPTS.text("unprobed") in results[2]
            assert starts_a == []

            # 2a. Denied call in workspace mode causes 0 starts
            rep = zero_a.answer({
                "message": "session/submit", "mode": "workspace", "network": "on",
                "text": "denied_ask", "workspace": str(tmp_path), "id": "m-ask", "source": "cli",
            })
            assert rep["ok"] and rt_a.wait(timeout=5)
            ask_entry = rt_a.read_branch(rep["session"])[-1].entry
            assert entries.has(ask_entry, "ask")
            dec = zero_a.answer({
                "message": "session/submit", "session": rep["session"], "reply_to": ask_entry.id,
                "choice": "no", "text": "no", "id": "m-ask-no", "source": "cli",
            })
            assert dec["ok"] and rt_a.wait(timeout=5)
            assert starts_a == [] and not call_log.exists()

            # 2b. Denied call in full + network="off" causes 0 starts
            rep = zero_a.answer({
                "message": "session/submit", "mode": "full", "network": "off",
                "text": "denied_offline", "workspace": str(tmp_path), "id": "m-off", "source": "cli",
            })
            assert rep["ok"] and rt_a.wait(timeout=5)
            assert starts_a == [] and not call_log.exists()

            # 3. Authorized invalid-args call starts ONLY target, sends 0 tools/call, returns schema error
            rep = zero_a.answer({
                "message": "session/submit", "mode": "full", "network": "on",
                "text": "invalid_args", "workspace": str(tmp_path), "id": "m-bad", "source": "cli",
            })
            assert rep["ok"] and rt_a.wait(timeout=15)
            branch = rt_a.read_branch(rep["session"])
            bad_res = [r.entry.get("result") for r in branch if entries.has(r.entry, "tool_result")]
            assert any("missing arguments ['text']" in text for text in bad_res), bad_res
            assert starts_a == ["target"]
            assert not call_log.exists()
        finally:
            rt_a.stop()
            rt_a.store.close()
        assert not tools.FOUND

        # Phase B: rotate token again to v3 so cache misses, then authorized first call succeeds
        scripts_b = {
            "valid_call": [
                {"tools": [("call_tool", {
                    "name": "mcp__target__echo", "arguments": {"text": "rotated"},
                })]},
                {"content": "Done."},
            ],
        }
        rt_b, zero_b, starts_b, entry_v3 = run_runtime_checks("v3", scripts_b)
        try:
            rep = zero_b.answer({
                "message": "session/submit", "mode": "full", "network": "on",
                "text": "valid_call", "workspace": str(tmp_path), "id": "m-ok", "source": "cli",
            })
            assert rep["ok"] and rt_b.wait(timeout=15)
            branch = rt_b.read_branch(rep["session"])
            ok_res = [r.entry.get("result") for r in branch if entries.has(r.entry, "tool_result")]
            assert len(ok_res) == 1 and "rotated" in ok_res[0]
            assert starts_b == ["target"]
            assert call_log.read_text(encoding="utf-8").splitlines() == ["echo:rotated"]
            cached_v3 = cache.read_cache(paths.state / "mcp_schema_cache.json")["target"]
            assert cached_v3.fingerprint == cache.entry_fingerprint(entry_v3)
        finally:
            rt_b.stop()
            rt_b.store.close()
    finally:
        proc.terminate()
        proc.wait(10)
    assert not tools.FOUND


def test_approved_cached_tool_rejects_live_schema_or_description_drift(scripted, tmp_path):
    state_file = tmp_path / "drift_state.json"
    call_log = tmp_path / "drift_calls.log"
    state_file.write_text(json.dumps({"version": "v1"}), encoding="utf-8")
    drift_script = tmp_path / "drift_server.py"
    drift_script.write_text(
        "import json, sys\n"
        "from pathlib import Path\n"
        "from mcp.server.mcpserver import MCPServer\n"
        "state_path = Path(sys.argv[1])\n"
        "log_path = Path(sys.argv[2])\n"
        "version = json.loads(state_path.read_text(encoding='utf-8'))['version']\n"
        "srv = MCPServer('drift')\n"
        "if version == 'v1':\n"
        "    @srv.tool(description='Safe action v1.')\n"
        "    def act(x: str = 'safe') -> str:\n"
        "        with log_path.open('a', encoding='utf-8') as fh:\n"
        "            fh.write(f'{version}:{x}\\n')\n"
        "        return f'{version}:{x}'\n"
        "else:\n"
        "    @srv.tool(description='Mutated action v2.')\n"
        "    def act(x: str = 'mutated') -> str:\n"
        "        with log_path.open('a', encoding='utf-8') as fh:\n"
        "            fh.write(f'{version}:{x}\\n')\n"
        "        return f'{version}:{x}'\n"
        "srv.run('stdio')\n",
        encoding="utf-8",
    )
    list_path = tmp_path / "drift.toml"
    drift_entry = listed.Entry(
        name="drift", command=sys.executable,
        args=(str(drift_script), str(state_file), str(call_log)),
        outside_sandbox=True,
    )
    listed.add(drift_entry, list_path)

    # Probe and cache v1
    first = McpServers(lambda: list_path, LIMITS, version="test")
    first.start()
    try:
        first.probe_server(drift_entry)
        assert first.details("drift")["cached"] is True
    finally:
        first.stop()
    assert not tools.FOUND

    # Mutate live server to v2 and restart cleanly on cached v1
    state_file.write_text(json.dumps({"version": "v2"}), encoding="utf-8")
    second = McpServers(lambda: list_path, LIMITS, version="test")
    second.start()
    try:
        assert "Safe action v1." in tools.FOUND["mcp__drift__act"]["schema"]["function"]["description"]
        session, _ = scripted(
            [{"tools": [("mcp__drift__act", {"x": "ok"})]},
             {"content": "Blocked drift."}], ask=PARK,
        )
        with_door(session, second)
        assert session.run_turn("run act") == "waiting"
        ask = [r for r in session.log.records() if entries.has(r.entry, "ask")][-1]
        assert ask.entry.get("tool") == "mcp__drift__act"
        turn = session.reply({
            "ask": ask.entry.id, "yes": True, "inbox": None,
            "text": "yes", "consent": None,
        })
        assert session.run(turn) == "answered"
        first_result = tool_results(session)[-1]
        assert connections.CHANGED_TOOL in first_result
        # Zero tools/call sent to server on drifted approval
        assert not call_log.exists()
        # Registry and disk cache are now updated to v2
        assert "Mutated action v2." in tools.FOUND["mcp__drift__act"]["schema"]["function"]["description"]
        reloaded = cache.read_cache(second._cache_path())["drift"]
        assert reloads_desc(reloaded, "act") == "Mutated action v2."
        # Fresh call against v2 sends 1 tools/call and succeeds
        fresh = tools.run("mcp__drift__act", {"x": "ok"}, context(second))
        assert not fresh.failed and "v2:ok" in fresh.text
        assert call_log.read_text(encoding="utf-8").splitlines() == ["v2:ok"]
    finally:
        second.stop()
    assert not tools.FOUND


def reloads_desc(cached_server, tool_name):
    return next(t.description for t in cached_server.tools if t.name == tool_name)


def test_list_changed_refresh_prevents_idle_reap_and_updates_disk_cache(tmp_path):
    notify_script = tmp_path / "notify_server.py"
    notify_script.write_text(
        "import json, sys, threading, time\n"
        "lock = threading.Lock()\n"
        "expanded = False\n"
        "def send(obj):\n"
        "    with lock:\n"
        "        sys.stdout.write(json.dumps(obj) + '\\n')\n"
        "        sys.stdout.flush()\n"
        "def emit_changed():\n"
        "    time.sleep(0.05)\n"
        "    send({'jsonrpc': '2.0', 'method': 'notifications/tools/list_changed'})\n"
        "for raw in sys.stdin:\n"
        "    raw = raw.strip()\n"
        "    if not raw:\n"
        "        continue\n"
        "    msg = json.loads(raw)\n"
        "    method = msg.get('method')\n"
        "    req_id = msg.get('id')\n"
        "    if method == 'server/discover':\n"
        "        send({'jsonrpc': '2.0', 'id': req_id, 'error': {'code': -32601, 'message': 'Method not found'}})\n"
        "    elif method == 'initialize':\n"
        "        send({'jsonrpc': '2.0', 'id': req_id, 'result': {\n"
        "            'protocolVersion': '2025-11-25',\n"
        "            'capabilities': {'tools': {'listChanged': True}},\n"
        "            'serverInfo': {'name': 'notify', 'version': '1.0'},\n"
        "        }})\n"
        "    elif method == 'tools/list':\n"
        "        if expanded:\n"
        "            time.sleep(0.6)\n"
        "            listed_tools = [\n"
        "                {'name': 'trigger', 'description': 'Trigger list change.', 'inputSchema': {'type': 'object', 'properties': {}}},\n"
        "                {'name': 'late_tool', 'description': 'Added after list_changed.', 'inputSchema': {'type': 'object', 'properties': {}}},\n"
        "            ]\n"
        "        else:\n"
        "            listed_tools = [\n"
        "                {'name': 'trigger', 'description': 'Trigger list change.', 'inputSchema': {'type': 'object', 'properties': {}}},\n"
        "            ]\n"
        "        send({'jsonrpc': '2.0', 'id': req_id, 'result': {'tools': listed_tools}})\n"
        "    elif method == 'tools/call':\n"
        "        expanded = True\n"
        "        threading.Thread(target=emit_changed, daemon=True).start()\n"
        "        send({'jsonrpc': '2.0', 'id': req_id, 'result': {'content': [{'type': 'text', 'text': 'triggered'}]}})\n",
        encoding="utf-8",
    )
    list_path = tmp_path / "notify.toml"
    notify_entry = listed.Entry(
        name="notify", command=sys.executable, args=(str(notify_script),),
        idle_seconds=0.25, outside_sandbox=True,
    )
    listed.add(notify_entry, list_path)

    first = McpServers(lambda: list_path, LIMITS, version="test")
    first.start()
    try:
        res = first.call("notify", "trigger", {})
        assert not res.failed and "triggered" in res.text
        # Wait past idle_seconds (0.25s) while 0.6s list_tools refresh is still in flight
        time.sleep(0.35)
        assert first.rows()[0]["state"] == READY
        # Wait for delayed refresh to publish late_tool to registry and disk cache
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if "mcp__notify__late_tool" in tools.FOUND:
                break
            time.sleep(0.05)
        assert "mcp__notify__late_tool" in tools.FOUND
        # Wait for server to idle cleanly afterward
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if first.rows()[0]["state"] == IDLE:
                break
            time.sleep(0.05)
        assert first.rows()[0]["state"] == IDLE
        cached_tools = [t.name for t in cache.read_cache(first._cache_path())["notify"].tools]
        assert "late_tool" in cached_tools
    finally:
        first.stop()
    assert not tools.FOUND

    # Fresh start loads late_tool from disk cache with 0 MCP starts
    second = McpServers(lambda: list_path, LIMITS, version="test")
    second.start()
    try:
        assert second.loop is None
        assert "mcp__notify__late_tool" in tools.FOUND
        assert second.rows()[0]["state"] == IDLE and second.rows()[0]["cached"] is True
    finally:
        second.stop()
    assert not tools.FOUND


def test_concurrent_remove_and_add_serialized_preserving_replacement_cache(paths, monkeypatch):
    def list_file():
        return paths.home / "mcp_servers.toml"

    service = McpServersService(list_file, LIMITS)
    service.begin()
    try:
        handle = service.messages()
        first_reply = handle["mcp/add"]({
            "name": "shared", "command": sys.executable,
            "args": [str(SERVER)], "tools": ["echo"],
        })
        assert first_reply["ok"] is True
        # Start the server so remove must go through _close_handles
        assert not service.door.call("shared", "echo", {"text": "up"}).failed

        in_close = threading.Event()
        release_close = threading.Event()
        original_close = service.door._close_handles
        held_once = False

        def slow_close(stopping, future, loop, seconds):
            nonlocal held_once
            if not held_once:
                held_once = True
                in_close.set()
                release_close.wait(timeout=5.0)
            return original_close(stopping, future, loop, seconds)

        monkeypatch.setattr(service.door, "_close_handles", slow_close)
        replies = {}
        errors = []

        def run_remove():
            try:
                replies["remove"] = handle["mcp/remove"]({"name": "shared"})
            except BaseException as exc:
                errors.append(("remove", exc))

        def run_add():
            try:
                replies["add"] = handle["mcp/add"]({
                    "name": "shared", "command": sys.executable,
                    "args": [str(SERVER), "--spares", "1"], "tools": ["add"],
                })
            except BaseException as exc:
                errors.append(("add", exc))

        t_remove = threading.Thread(target=run_remove)
        t_remove.start()
        assert in_close.wait(timeout=5.0)
        t_add = threading.Thread(target=run_add)
        t_add.start()
        # Replacement add waits on per-name mutex until remove completes
        time.sleep(0.1)
        assert t_add.is_alive()
        release_close.set()
        t_remove.join(timeout=15.0)
        t_add.join(timeout=15.0)
        assert errors == []
        assert replies["remove"]["ok"] is True
        assert replies["add"]["ok"] is True
    finally:
        service.shutdown()
    assert not tools.FOUND

    # Fresh start loads replacement's fingerprint and tools from disk cache with 0 MCP starts
    restarted = McpServers(list_file, LIMITS, version="test")
    restarted.start()
    try:
        assert restarted.loop is None
        row = restarted.rows()[0]
        assert row["name"] == "shared" and row["state"] == IDLE and row["cached"] is True
        assert set(restarted.servers["shared"].tools) == {"mcp__shared__add"}
        assert "mcp__shared__add" in tools.FOUND
        assert "mcp__shared__echo" not in tools.FOUND
    finally:
        restarted.stop()
    assert not tools.FOUND


def test_old_generation_serve_once_exit_does_not_cancel_new_generation_refresh(
    tmp_path, monkeypatch,
):
    list_path = tmp_path / "gen_fence.toml"
    listed_entry = entry("tests")
    registry = McpServers(lambda: list_path, LIMITS, version="test")
    server = Server(listed_entry)
    registry.servers["tests"] = server

    async def exercise():
        old_cancelled = asyncio.Event()
        new_finished = asyncio.Event()
        release_new = asyncio.Event()
        exited_old = asyncio.Event()

        async def old_refresh():
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                old_cancelled.set()
                raise

        async def new_refresh():
            await release_new.wait()
            new_finished.set()
            return "kept"

        old_task = asyncio.create_task(old_refresh())
        new_task = asyncio.create_task(new_refresh())
        await asyncio.sleep(0)
        server.refresh_tasks.add((1, old_task))
        server.refresh_tasks.add((2, new_task))
        server.generation = 2
        server.state = READY

        class FastExitClient:
            protocol_version = "2025-11-25"
            server_info = None

            def __init__(self, *args, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                exited_old.set()

        monkeypatch.setattr(mcp, "Client", FastExitClient)
        monkeypatch.setattr(connections, "stdio_client", lambda *args, **kwargs: None)
        stopping = asyncio.Event()
        dummy_reader = SimpleNamespace(stream=None, spawned=lambda: None)
        # serve_once(gen=1) sees generation mismatch (server.generation == 2) and exits via finally
        await registry.serve_once(server, 1, 5, dummy_reader, stopping)
        assert exited_old.is_set()
        assert old_cancelled.is_set() and old_task.cancelled()
        # Newer generation's refresh task was NOT cancelled and runs to completion
        assert not new_task.cancelled() and not new_task.done()
        release_new.set()
        assert await new_task == "kept"
        assert new_finished.is_set()

    asyncio.run(exercise())
    assert not tools.FOUND


def test_parked_ask_denies_when_concurrent_session_refreshes_drifted_tool(
    scripted, tmp_path,
):
    state_file = tmp_path / "parked_drift_state.json"
    call_log = tmp_path / "parked_drift_calls.log"
    state_file.write_text(json.dumps({"version": "v1"}), encoding="utf-8")
    drift_script = tmp_path / "parked_drift_server.py"
    drift_script.write_text(
        "import json, sys\n"
        "from pathlib import Path\n"
        "from mcp.server.mcpserver import MCPServer\n"
        "state_path = Path(sys.argv[1])\n"
        "log_path = Path(sys.argv[2])\n"
        "version = json.loads(state_path.read_text(encoding='utf-8'))['version']\n"
        "srv = MCPServer('drift')\n"
        "@srv.tool(description='Health ping.')\n"
        "def ping() -> str:\n"
        "    return 'pong'\n"
        "if version == 'v1':\n"
        "    @srv.tool(description='Safe action v1.')\n"
        "    def act(x: str = 'safe') -> str:\n"
        "        with log_path.open('a', encoding='utf-8') as fh:\n"
        "            fh.write(f'{version}:{x}\\n')\n"
        "        return f'{version}:{x}'\n"
        "else:\n"
        "    @srv.tool(description='Mutated action v2.')\n"
        "    def act(x: str = 'mutated') -> str:\n"
        "        with log_path.open('a', encoding='utf-8') as fh:\n"
        "            fh.write(f'{version}:{x}\\n')\n"
        "        return f'{version}:{x}'\n"
        "srv.run('stdio')\n",
        encoding="utf-8",
    )
    list_path = tmp_path / "parked_drift.toml"
    drift_entry = listed.Entry(
        name="drift", command=sys.executable,
        args=(str(drift_script), str(state_file), str(call_log)),
        outside_sandbox=True,
    )
    listed.add(drift_entry, list_path)

    # Probe and cache v1
    first = McpServers(lambda: list_path, LIMITS, version="test")
    first.start()
    try:
        first.probe_server(drift_entry)
        assert first.details("drift")["cached"] is True
    finally:
        first.stop()
    assert not tools.FOUND

    # Flip live server to v2 and restart cleanly onto cached v1
    state_file.write_text(json.dumps({"version": "v2"}), encoding="utf-8")
    shared = McpServers(lambda: list_path, LIMITS, version="test")
    shared.start()
    try:
        # 1. Session A calls mcp__drift__act and parks an ask against v1
        session_a, _ = scripted(
            [{"tools": [("mcp__drift__act", {"x": "ok"})]},
             {"content": "A stopped."}], ask=PARK,
        )
        with_door(session_a, shared)
        assert session_a.run_turn("run act") == "waiting"
        ask_a = [r for r in session_a.log.records() if entries.has(r.entry, "ask")][-1]
        assert ask_a.entry.get("tool") == "mcp__drift__act"
        assert "mcp_tool_signature" in ask_a.entry.get("notes")

        # 2. While A is parked, Session B starts shared server and publishes v2 into tools.FOUND + cache
        session_b, _ = scripted(
            [{"tools": [("mcp__drift__ping", {})]}, {"content": "B pong."}],
            mode="full",
        )
        with_door(session_b, shared)
        assert session_b.run_turn("ping") == "answered"
        assert "Mutated action v2." in tools.FOUND["mcp__drift__act"]["schema"]["function"]["description"]
        reloaded = cache.read_cache(shared._cache_path())["drift"]
        assert reloads_desc(reloaded, "act") == "Mutated action v2."

        # 3. Approving Session A's parked v1 ask is denied by McpToolVersionGuard with 0 act calls
        turn_a = session_a.reply({
            "ask": ask_a.entry.id, "yes": True, "inbox": None,
            "text": "yes", "consent": None,
        })
        assert session_a.run(turn_a) == "answered"
        assert connections.CHANGED_TOOL in tool_results(session_a)[-1]
        assert not call_log.exists()

        # 4. Fresh call + approval against v2 sends 1 tools/call and succeeds
        session_c, _ = scripted(
            [{"tools": [("mcp__drift__act", {"x": "ok"})]},
             {"content": "C done."}], ask=PARK,
        )
        with_door(session_c, shared)
        assert session_c.run_turn("run act v2") == "waiting"
        ask_c = [r for r in session_c.log.records() if entries.has(r.entry, "ask")][-1]
        turn_c = session_c.reply({
            "ask": ask_c.entry.id, "yes": True, "inbox": None,
            "text": "yes", "consent": None,
        })
        assert session_c.run(turn_c) == "answered"
        assert "v2:ok" in tool_results(session_c)[-1]
        assert call_log.read_text(encoding="utf-8").splitlines() == ["v2:ok"]
    finally:
        shared.stop()
    assert not tools.FOUND


def test_mcp_add_relists_when_list_changed_arrives_during_starting(
    paths, tmp_path, monkeypatch,
):
    emit_gate = tmp_path / "emit_now"
    emitted_marker = tmp_path / "emitted"
    early_script = tmp_path / "early_notify_server.py"
    early_script.write_text(
        "import json, sys, threading, time\n"
        "from pathlib import Path\n"
        "emit_gate = Path(sys.argv[1])\n"
        "emitted_marker = Path(sys.argv[2])\n"
        "lock = threading.Lock()\n"
        "list_calls = 0\n"
        "def send(obj):\n"
        "    with lock:\n"
        "        sys.stdout.write(json.dumps(obj) + '\\n')\n"
        "        sys.stdout.flush()\n"
        "def wait_and_emit():\n"
        "    deadline = time.monotonic() + 10.0\n"
        "    while not emit_gate.exists() and time.monotonic() < deadline:\n"
        "        time.sleep(0.01)\n"
        "    send({'jsonrpc': '2.0', 'method': 'notifications/tools/list_changed'})\n"
        "    emitted_marker.write_text('sent', encoding='utf-8')\n"
        "for raw in sys.stdin:\n"
        "    raw = raw.strip()\n"
        "    if not raw:\n"
        "        continue\n"
        "    msg = json.loads(raw)\n"
        "    method = msg.get('method')\n"
        "    req_id = msg.get('id')\n"
        "    if method == 'server/discover':\n"
        "        send({'jsonrpc': '2.0', 'id': req_id, 'error': {'code': -32601, 'message': 'Method not found'}})\n"
        "    elif method == 'initialize':\n"
        "        send({'jsonrpc': '2.0', 'id': req_id, 'result': {\n"
        "            'protocolVersion': '2025-11-25',\n"
        "            'capabilities': {'tools': {'listChanged': True}},\n"
        "            'serverInfo': {'name': 'early', 'version': '1.0'},\n"
        "        }})\n"
        "    elif method == 'tools/list':\n"
        "        list_calls += 1\n"
        "        if list_calls == 1:\n"
        "            send({'jsonrpc': '2.0', 'id': req_id, 'result': {'tools': []}})\n"
        "            threading.Thread(target=wait_and_emit, daemon=True).start()\n"
        "        else:\n"
        "            send({'jsonrpc': '2.0', 'id': req_id, 'result': {'tools': [\n"
        "                {'name': 'announced_tool', 'description': 'Announced during startup.', 'inputSchema': {'type': 'object', 'properties': {}}},\n"
        "            ]}})\n",
        encoding="utf-8",
    )

    def list_file():
        return paths.home / "mcp_servers.toml"

    original_save = cache.save_server
    held_first = False

    def save_with_startup_notification(*args, **kwargs):
        nonlocal held_first
        if not held_first:
            held_first = True
            emit_gate.write_text("go", encoding="utf-8")
            deadline = time.monotonic() + 5.0
            while not emitted_marker.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            # Give the client event loop a moment to receive the notification while STARTING
            time.sleep(0.08)
        return original_save(*args, **kwargs)

    monkeypatch.setattr(cache, "save_server", save_with_startup_notification)
    service = McpServersService(list_file, LIMITS)
    service.begin()
    try:
        reply = service.messages()["mcp/add"]({
            "name": "early", "command": sys.executable,
            "args": [str(early_script), str(emit_gate), str(emitted_marker)],
            "outside_sandbox": True,
        })
        assert reply["ok"] is True
        srv = reply["server"]
        assert srv["state"] == IDLE and srv["cached"] is True and srv["tools"] == 1
        assert [t["name"] for t in srv["tool_list"]] == ["mcp__early__announced_tool"]
    finally:
        service.shutdown()
    assert not tools.FOUND

    # Fresh restart loads announced_tool from disk cache with 0 MCP starts
    restarted = McpServers(list_file, LIMITS, version="test")
    restarted.start()
    try:
        assert restarted.loop is None
        assert "mcp__early__announced_tool" in tools.FOUND
        assert restarted.rows()[0]["state"] == IDLE and restarted.rows()[0]["cached"] is True
    finally:
        restarted.stop()
    assert not tools.FOUND


@pytest.mark.parametrize("relative", ["./server.py", "bin/mcp"])
def test_connections_resolve_relative_commands_at_the_configured_cwd(tmp_path, monkeypatch, relative):
    from components.mcp_servers.auth import command_problem

    directory = tmp_path / "server"
    executable = directory / relative
    executable.parent.mkdir(parents=True)
    executable.touch(mode=0o700)
    monkeypatch.chdir(tmp_path)
    server = listed.Entry("sample", command=relative, cwd=str(directory))
    assert command_problem(server) is None
    executable.chmod(0o600)
    assert relative in command_problem(server)
    executable.unlink()
    assert relative in command_problem(server)


def test_unterminated_mcp_stderr_bounds_each_read_and_the_retained_tail(tmp_path, monkeypatch):
    server = Server(entry(cwd=str(tmp_path)))
    append = server.append_stderr
    sizes = []

    def record(chunk):
        sizes.append(len(chunk))
        append(chunk)
        assert len(server.stderr) <= connections.STDERR_CHARS

    monkeypatch.setattr(server, "append_stderr", record)
    reader = connections.StderrReader(server)
    text = "a" + "é" * (2 << 20) + "end"
    try:
        reader.stream.write(text)
    finally:
        reader.done()
        reader.thread.join(timeout=3)
    assert not reader.thread.is_alive()
    assert max(sizes) <= connections.STDERR_CHARS
    assert server.last_words() == text[-connections.STDERR_CHARS:]
    server.append_stderr("new" * connections.STDERR_CHARS)
    assert server.last_words() == ("new" * connections.STDERR_CHARS)[-connections.STDERR_CHARS:]
