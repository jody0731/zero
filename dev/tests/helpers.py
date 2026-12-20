"""Reading back what a test session did."""

import re
import subprocess
from contextlib import contextmanager
from pathlib import Path

import settings
import components.shell.tool as bash_tool
from components.permissions.asks import Asks
from components.permissions.modes import MODES
from core import entries, timeline
from core.hooks import Hook
from core.llm import Draft, check_tool_results
from components.model.apis import chat_completions
from components.sandbox.sandbox import Sandbox
from sessions.entries import build_record


# The time ZERO puts at the end of each user message
SENT_AT_END = re.compile(r"\n\n\[Sent [^\]]+\]$")


def init_git_worktree(folder):
    """Create a Git worktree under the test's scratch folder."""
    folder.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "-c", "init.templateDir=", "init", "--initial-branch=main", "--quiet"],
        cwd=folder, check=True,
    )


def unsent(found):
    """A message's text, a message or a list of them, without the time at
    the end of each user message."""
    if found is None:
        return None
    if isinstance(found, str):
        return SENT_AT_END.sub("", found)
    if isinstance(found, dict):
        if isinstance(found.get("content"), str):
            return {**found, "content": unsent(found["content"])}
        return found
    return [unsent(item) for item in found]


def bash(*commands):
    """A scripted reply with one bash call per command."""
    return {"tools": [("run_command", {"command": command}) for command in commands]}


def ASK_ALL(call):
    """Every call asks."""
    return True


def asks_for(program):
    """A bash call whose command starts with `program` asks."""

    def when(call):
        words = str(call.args.get("command", "")).split()
        return call.name == "run_command" and words[:1] == [program]

    return when


class AskWhen(Hook):
    """Mark matching calls for permission when there is no tool crossing."""

    def __init__(self, when, reason="the call asks first"):
        self.when = when
        self.reason = reason

    def before_tool(self, call):
        if call.notes.get("rule") is None and self.when(call):
            call.notes["rule"] = {
                "rule": "ask_when", "action": "ask", "reason": self.reason,
                "about": "It asks first.",
            }
        return None


def attach_ask_when(session, when, *, confinement=None):
    mode = session.tool_context["mode"]
    if when is not None and confinement is None and MODES[mode].decides is not None:
        hooks = session.hooks.hooks
        index = next(i for i, hook in enumerate(hooks) if isinstance(hook, Asks))
        hooks.insert(index + 1, AskWhen(when))
    return session


def kept(workspace, **walls):
    """Keep the sandbox on when tests supply a box explicitly."""
    return Sandbox(workspace, **walls)


def run_bash(command, **options):
    """bash as a session runs it: with the session's limits (settings.DEFAULTS
    as they stand, so a test can shorten them), unless the test passes its own."""
    return bash_tool.run_command(command, **{"limits": settings.LiveSettings(), **options})


def saved_turn(session, index=0):
    return timeline.turns(session.log.records())[index]


def tool_results(session, index=0):
    turn = saved_turn(session, index)
    return [c["result"] for step in turn["steps"] for c in step["tool_calls"]]


def assert_history_valid(messages):
    """Every tool call has exactly one result, or the next API call would fail."""
    if messages and isinstance(messages[0], entries.Entry):
        check_tool_results(messages)
        return
    results = [m["tool_call_id"] for m in messages if m["role"] == "tool"]
    for m in messages:
        for call in m.get("tool_calls") or []:
            assert results.count(call["id"]) == 1, call["id"]


def wire_history(session):
    """The Chat projection of a session's canonical history, for wire assertions."""
    route = getattr(getattr(session.model, "server", None), "history_route", None)
    return chat_completions.messages(session.entries, route=route)


def recorded_entries(records):
    """The entry timeline of a test log that mixes fixtures and saved records."""
    return tuple(r.entry for r in entry_records(records))


def entry_records(records):
    """Build native records from compact test descriptions or encoded entries."""
    result = []
    for index, row in enumerate(records, 1):
        if isinstance(row, timeline.LogRecord):
            result.append(row)
            continue
        if isinstance(row.get("entry"), dict):
            result.append(timeline.read_record(row))
            continue
        seq = row.get("seq", index)
        recorded_at = row.get("time", "2026-11-07T21:47:00-05:00")
        kind = row["type"]
        fields = {key: value for key, value in row.items()
                  if key not in ("type", "seq", "parent", "time", "format")}
        if kind == "assistant" and (message := fields.pop("message", None)) is not None:
            fields["entry"] = assistant_entry(message)
        if kind == "compaction":
            children = []
            if "system_prompt" in fields:
                children.append(entries.make("system_prompt", fields={"text": fields.pop("system_prompt")}))
            if fields.get("summary"):
                children.append(entries.make("text", origin="model", fields={"text": fields.pop("summary")}))
            fields["entries"] = tuple(children)
            kind = "context/compaction_handoff"
        if kind in ("compaction_failed", "nothing_to_compact"):
            kind = f"context/{kind}"
        result.append(build_record(
            seq, kind, row.get("parent"), recorded_at=recorded_at,
            fields=fields, entry_id=f"record-{seq}" if kind != "ask" else None,
        ))
    return result


def assistant_entry(message):
    """Build a reply fixture from a provider-shaped message."""
    draft = Draft()
    draft.content = message.get("content")
    draft.reasoning = message.get("reasoning_content")
    for index, call in enumerate(message.get("tool_calls") or ()):
        draft.calls[index] = {"id": call["id"], **call["function"]}
    state = message.get("provider_state") or {}
    for kind, key in (("response_item", "items"), ("reasoning_detail", "reasoning_details")):
        draft.continuation_items[kind] = {
            index: {"item": item} for index, item in enumerate(state.get(key, ()))
        }
    draft.continuation_items["thought_signature"] = {
        index: {**signature, "call_id": call_id}
        for index, (call_id, signature) in enumerate(state.get("thought_signatures", {}).items())
    }
    return draft.entry(route=state.get("route"))


def wire_entries(messages):
    """Envelope fixtures expressed in the provider's request vocabulary."""
    result = []
    for message in messages:
        role = message["role"]
        text = message.get("content", "")
        if role == "assistant":
            node = assistant_entry(message)
            node = entries.Entry(node.type, id=f"reply-{len(result)}", origin="model",
                                 created_at="2026-11-07T21:47:00-05:00",
                                 entries=node.entries, fields=node.fields)
        elif role == "tool":
            node = entries.make(
                "tool_result", id=f"result-{len(result)}", origin="tool",
                created_at="2026-11-07T21:47:00-05:00",
                links=(entries.Link("answers", message["tool_call_id"]),),
                fields={"result": text},
            )
        else:
            kind = "system_prompt" if role == "system" else "text"
            node = entries.root(kind, role, text=text)
        result.append(node)
    return tuple(result)


class Reader:
    """What the CLI's readers ask the server for (sessions, history, jobs),
    answered in-process by a runtime over the same folders: for tests that set
    up a database and logs by hand, with no server running."""

    def __init__(self, paths):
        from server.main import build_runtime

        self.runtime = build_runtime(paths)

    def sessions(self):
        return self.runtime.sessions()

    def history(self, session, after=0, limit=None):
        from server import replies

        records, earlier = self.runtime.history(session, after, limit)
        wire = [
            item
            for row, owner in self.runtime.record_sessions(session, records)
            if (item := replies.record(row, session=owner)) is not None
        ]
        return wire, earlier

    def jobs(self, session=None):
        return self.runtime.services["jobs"].rows(session)


@contextmanager
def turn_running(runtime, sid):
    """The session held as if a turn of it ran (a runner of the test's own),
    so what waits for its turn's end is refused meanwhile."""
    state = runtime.state(sid)
    with state.lock:
        runtime.hold_runner(state, object())
    try:
        yield
    finally:
        with state.lock:
            runtime.let_go(state, leaving=False)


@contextmanager
def in_process_server(paths, script, monkeypatch, **runtime_options):
    """Serve the real protocol and watches in-process over anonymous pipes."""
    import os
    import struct
    import threading

    import assembly
    from client import transport
    from dev.evalkit.scripted import ScriptedModel
    from server.main import build_runtime
    from server.server import Server

    config = settings.Config(paths.home / "config.toml")

    def session(sid, info, log=None, **options):
        return assembly.server_session(
            paths, sid, info, log=log, config=config,
            client=ScriptedModel(script), instructions=None, **options,
        )

    runtime = build_runtime(paths, session, config=config, model="scripted",
                            default_model="scripted", mcp_servers=None, **runtime_options)
    server = Server(runtime, paths)
    wait_listener = runtime.watcher_hub.add_wait_listener(server.wait_registry.notify)
    runtime.start()
    server.message_replies.start()
    threads = []

    class Pipe:
        def __init__(self, read_fd, write_fd):
            self.reader = os.fdopen(read_fd, "rb", buffering=0)
            self.writer = os.fdopen(write_fd, "wb", buffering=0)

        def fileno(self):
            return self.reader.fileno()

        def getsockopt(self, *args):
            return struct.pack("3i", os.getpid(), os.getuid(), os.getgid())

        def settimeout(self, seconds):
            pass

        def setblocking(self, flag):
            os.set_blocking(self.reader.fileno(), flag)
            os.set_blocking(self.writer.fileno(), flag)

        def send(self, data):
            return self.writer.write(data)

        def sendall(self, data):
            pending = memoryview(data)
            while pending:
                pending = pending[self.writer.write(pending):]

        def recv(self, size):
            return self.reader.read(size)

        def makefile(self, *, encoding):
            return os.fdopen(os.dup(self.fileno()), encoding=encoding)

        def shutdown(self, how):
            self.writer.close()

        def close(self):
            self.writer.close()
            self.reader.close()

        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.close()

    def serve(accepted):
        detached = False
        try:
            detached = bool(server.serve_connection(accepted))
        finally:
            if not detached:
                accepted.close()

    def connect(path, timeout=30):
        assert path == paths.socket
        client_read, server_write = os.pipe()
        server_read, client_write = os.pipe()
        client = Pipe(client_read, client_write)
        accepted = Pipe(server_read, server_write)
        worker = threading.Thread(target=serve, args=(accepted,), daemon=True)
        threads.append(worker)
        worker.start()
        return client

    with monkeypatch.context() as patch:
        patch.setattr(transport, "connect", connect)
        try:
            yield server
        finally:
            server.stop()
            server.wait_registry.close("stopped")
            runtime.watcher_hub.remove_wait_listener(wait_listener)
            runtime.stop()
            runtime.close_watchers("stopped")
            for worker in threads:
                worker.join(1)
                assert not worker.is_alive()
            runtime.store.close()


@contextmanager
def server_process(paths, tmp_path, script, idle_minutes=5, *, use_config=False,
                   simulate_chrome=False, shared_script=False, user_files=False, virtual_display=False):
    """ZERO's server with a scripted model in a process of its own (not the
    test's: a server in the test's process takes every child of the test for
    one of its own commands). Its workspace is tmp_path/work; yields once it
    answers, stopped after."""
    import json
    import os
    import subprocess
    import sys
    import time

    from client.connection import NotRunning, request
    from paths import write_whole
    from protocol import version

    serve = Path(__file__).resolve().parent / "serve_scripted.py"
    config = tmp_path / "server-script.json"
    (tmp_path / "work").mkdir(exist_ok=True)
    write_whole(config, json.dumps({
        "workspace": str(tmp_path / "work"), "script": script,
        "server_idle_minutes": idle_minutes,
        "use_config": use_config, "simulate_chrome": simulate_chrome,
        "shared_script": shared_script, "user_files": user_files, "virtual_display": virtual_display,
    }))
    process = subprocess.Popen(
        ["setsid", sys.executable, str(serve), str(config)],
        env={**os.environ, "ZERO_HOME": str(paths.home)},
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL)
    deadline = time.monotonic() + 15
    while True:
        try:
            reply = request(
                paths.socket,
                {"message": "server/hello", "protocol": version.PROTOCOL},
                1,
            )
            assert reply.get("ok"), f"scripted server refused hello: {reply}"
            break
        except (NotRunning, OSError):
            if time.monotonic() > deadline or process.poll() is not None:
                process.kill()
                raise AssertionError("the scripted server didn't start")
            time.sleep(0.05)
    try:
        yield process
    finally:
        process.terminate()
        try:
            process.wait(15)
        except subprocess.TimeoutExpired:
            process.kill()
