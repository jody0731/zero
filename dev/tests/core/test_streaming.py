"""Streamed replies: a reply built from its chunks, the clock on silence
for the consent check, and drafts from the engine through the
server to the CLI, never into the log."""

import io
import json
import queue
import socket
import threading
import time
from contextlib import ExitStack, contextmanager
from types import SimpleNamespace

import pytest
from openai.types.chat import ChatCompletionChunk

import settings
from apps.http_door import door
from client import connection
from core.control import Control
from core import entries, llm, timeline
from core.llm import CutShort, Draft, InterruptedStream, NoReply, complete
from protocol.entries import assistant_text, entry_type
from server.runtime import Watcher
from server import server as server_module
from components.model.apis import chat_completions
from components.model.servers import Model
from components.permissions.consent import Consent
from dev.evalkit.scripted import ScriptedModel
from helpers import bash, in_process_server, wire_entries
from test_runtime import kinds, log_of, run_until_idle, send


def chunk(delta=None, finish_reason=None, usage=None):
    body = {"id": "c", "object": "chat.completion.chunk", "created": 0,
            "model": "m", "choices": []}
    if delta is not None or finish_reason is not None:
        # Validated as "stop"; the reason itself is set after
        body["choices"] = [{"index": 0, "delta": delta or {},
                            "finish_reason": finish_reason and "stop"}]
    if usage is not None:
        body["usage"] = usage
    made = ChatCompletionChunk.model_validate(body)
    # The SDK builds chunks without checking them, so a reason its types
    # don't list still reaches the harness
    if finish_reason is not None:
        made.choices[0].finish_reason = finish_reason
    return made


class Client:
    """A client whose stream is the chunks given, then the end."""

    def __init__(self, chunks):
        self.chunks = chunks
        self.chat = self.completions = self

    def create(self, **options):
        self.options = options
        return iter(self.chunks)

    def post(self, path, *, body, **options):
        return self.create(**body)


# ------------------------------------------------------------ the reply


def test_a_reply_is_built_from_its_chunks():
    chunks = [
        chunk({"role": "assistant", "content": ""}),
        chunk({"reasoning_content": "Look at "}),
        chunk({"reasoning_content": "the disk."}),
        chunk({"content": "Let me "}),
        chunk({"content": "check."}),
        chunk({"tool_calls": [{"index": 0, "id": "call_a", "type": "function",
                               "function": {"name": "run_command", "arguments": '{"comm'}}]}),
        chunk({"tool_calls": [{"index": 0, "function": {"arguments": 'and": "df"}'}}]}),
        chunk({"tool_calls": [{"index": 1, "id": "call_b", "type": "function",
                               "function": {"name": "job", "arguments": "{}"}}]}),
        chunk({}, "tool_calls"),
        # The cache's hits, in the last chunk
        chunk(usage={"prompt_tokens": 900, "completion_tokens": 40,
                     "total_tokens": 940,
                     "prompt_tokens_details": {"cached_tokens": 700}}),
    ]
    client = Client(chunks)
    conversation = wire_entries([{"role": "user", "content": "q"}])
    reply = complete(chat_completions, client, "m", conversation, silence=5, tools=[])
    assert client.options["stream"] is True
    assert client.options["stream_options"] == {"include_usage": True}
    assert reply.content == "Let me check."
    assert reply.reasoning == "Look at the disk."
    assert reply.finish_reason == "tool_calls"
    calls = [(c.id, c.get("name"), c.get("arguments")) for c in reply.tool_calls]
    assert calls == [("call_a", "run_command", '{"command": "df"}'), ("call_b", "job", "{}")]
    # As ZERO keeps it in the native entry, reasoning and tool calls stay intact
    assert reply.entry.type == "chat/assistant_reply"
    assert [child.type for child in reply.entry.entries] == [
        "chat/reasoning", "chat/text", "tools/call", "tools/call",
    ]
    assert reply.entry.entries[0].get("text") == "Look at the disk."
    assert reply.entry.entries[1].get("text") == "Let me check."
    assert [(c.id, c.get("name"), c.get("arguments"))
            for c in entries.tool_calls(reply.entry)] == [
        ("call_a", "run_command", '{"command": "df"}'),
        ("call_b", "job", "{}"),
    ]
    assert (reply.prompt_tokens, reply.cached_tokens, reply.completion_tokens) == (
        900, 700, 40
    )


@pytest.mark.parametrize("usage, expected", [
    (None, (None, None, None)),
    ({"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}, (0, 0, 0)),
])
def test_chat_usage_distinguishes_missing_from_measured_zero(usage, expected):
    reply = complete(chat_completions, Client([
        chunk({"content": "hi"}), chunk({}, "stop", usage=usage),
    ]), "m", [], silence=5)
    assert (reply.prompt_tokens, reply.cached_tokens, reply.completion_tokens) == expected


def test_what_counts_as_a_token():
    draft = Draft()
    fold = chat_completions.fold
    # A role alone and an empty delta carry nothing: the clock keeps running
    assert not fold(draft, chunk({"role": "assistant", "content": ""}))
    assert not fold(draft, chunk({}))
    assert fold(draft, chunk({"reasoning_content": "hm"}))
    assert fold(draft, chunk({"content": "a"}))
    assert fold(draft, chunk({}, "stop"))


def test_each_chunk_that_carries_something_reaches_on_delta():
    seen = []
    complete(
        chat_completions,
        Client([chunk({"content": "a"}), chunk({}), chunk({"content": "b"}),
                chunk({}, "stop")]),
        "m", [], silence=5, on_delta=lambda draft: seen.append(draft.content),
    )
    assert seen == ["a", "ab", "ab"]


def test_draft_slices_and_counts_chunks_without_joining_the_prefix():
    draft = Draft()
    draft.content = "prefix " * 1000
    draft.add_content("🐈")
    draft.add_content("")
    draft.add_content(" tail")
    draft.reasoning = None
    assert draft.reasoning is None and draft.reasoning_length == 0
    draft.add_reasoning("thinking")
    draft.add_reasoning(" again")
    assert draft.content_length == 7006 and draft.reasoning_length == 14
    assert draft.content_since(7000) == "🐈 tail"
    assert draft.content_since(7001) == " tail"
    assert draft.content_since(7003) == "ail"
    assert draft.content_since(7006) == ""
    assert draft._content is None and draft._reasoning is None
    assert draft.content == "prefix " * 1000 + "🐈 tail"
    assert draft.reasoning == "thinking again"
    draft.content += "!"
    draft.reasoning += "!"
    draft.add_content("?")
    draft.add_reasoning("?")
    assert draft.content_since(7006) == "!?"
    assert draft.reasoning == "thinking again!?"


def test_a_cut_short_stream_raises():
    for chunks, said in [
        ([chunk({"content": "half"})], "the stream ended before the reply did"),
        ([chunk({"content": "x"}), chunk({}, "stop")], None),
        # A finish reason the API doesn't name: the reply didn't complete
        ([chunk({"content": "x"}), chunk({}, "aborted")],
         "the reply didn't complete (aborted)"),
    ]:
        if said is None:
            reply = complete(chat_completions, Client(chunks), "m", [],
                             silence=5)
            assert reply.content == "x"
            continue
        try:
            complete(chat_completions, Client(chunks), "m", [], silence=5)
        except CutShort as error:
            assert str(error) == said
        else:
            raise AssertionError("no CutShort")


# ------------------------------------------------------------ the checkers


def test_a_consent_check_gone_silent_is_not_a_yes():
    model = ScriptedModel([{"content": '{"yes": true, "reason": "x"}', "silent": 5}])
    consent = Consent(Model("scripted", model, timeout=0.2))
    verdict_ = consent.decide({"tool": "run_command", "command": "x", "why": "y"}, "yes")
    assert verdict_["yes"] is False
    assert "NoReply" in verdict_["error"]


def test_a_stop_ends_a_call_at_once():
    model = ScriptedModel([{"content": "late", "silent": 5}])
    control = Control()
    threading.Timer(0.2, control.stop.set).start()
    started = time.monotonic()
    try:
        complete(chat_completions, model, "m", [], silence=10,
                 check=control.check)
    except KeyboardInterrupt:
        pass
    else:
        raise AssertionError("the stop didn't end the call")
    assert time.monotonic() - started < 1
    assert model.streams[0].closed.is_set()


@pytest.mark.parametrize(("pending", "ending"), [
    ("event", KeyboardInterrupt),
    ("end", NoReply),
    ("error", KeyboardInterrupt),
])
def test_a_full_model_queue_releases_the_reader_on_cancel(monkeypatch, pending, ending):
    blocked = threading.Event()
    queues = []
    readers = []
    closed = threading.Event()

    class ObservedQueue(queue.Queue):
        def __init__(self, maxsize=0):
            super().__init__(maxsize)
            queues.append(self)

        def put(self, item, *args, **kwargs):
            try:
                return super().put(item, *args, **kwargs)
            except queue.Full:
                assert item[0] == pending
                blocked.set()
                raise

    class Stream:
        def __iter__(self):
            readers.append(threading.current_thread())
            yield object()
            if pending == "event":
                yield object()
                pytest.fail("the model read past the full queue")
            if pending == "error":
                raise OSError("model connection lost")

        def close(self):
            closed.set()

    monkeypatch.setattr(llm, "STREAM_QUEUE_MAX", 1)
    monkeypatch.setattr(llm, "queue", SimpleNamespace(
        Queue=ObservedQueue, Empty=queue.Empty, Full=queue.Full,
    ))
    control = Control()

    def check():
        assert blocked.wait(3), "the producer never hit backpressure"
        assert queues[0].maxsize == queues[0].qsize() == 1
        if ending is KeyboardInterrupt:
            control.stop.set()
            control.check()

    api = SimpleNamespace(open_stream=lambda *_: Stream())
    with pytest.raises(ending):
        complete(api, None, "m", [], silence=0.05, check=check)
    assert closed.is_set()
    readers[0].join(3)
    assert not readers[0].is_alive()


def test_no_reply_names_where_the_silence_fell():
    for item, kind, said in [
        ({"content": "x", "silent": 5}, NoReply, "no reply from the model in 0.2 s"),
        ({"content": "xy", "stall_after": 1}, InterruptedStream, "the model went silent for 0.2 s"),
    ]:
        with pytest.raises(kind) as caught:
            complete(chat_completions, ScriptedModel([item]), "m", [], silence=0.2)
        assert str(caught.value) == said
        if kind is InterruptedStream:
            assert isinstance(caught.value.__cause__, NoReply)


def test_prompt_progress_keeps_a_call_alive_while_the_server_reads():
    # llama.cpp reads a long prompt for minutes before its first token; asked
    # with return_progress it sends progress chunks, signs of life
    reply = complete(chat_completions, ScriptedModel([
        {"content": "read", "progress": 0.6}]), "m", [], silence=0.3)
    assert reply.content == "read"
    # Keep-alives are no sign of life: a server stuck still sends them
    try:
        complete(chat_completions, ScriptedModel([
            {"content": "x", "keepalive": 0.6}]), "m", [], silence=0.3)
    except NoReply:
        pass
    else:
        raise AssertionError("no NoReply")


def test_prompt_progress_is_asked_for_only_when_told():
    fields = chat_completions.request("m", [], prefill_progress=True)
    assert fields["extra_body"] == {"return_progress": True}
    assert "extra_body" not in chat_completions.request("m", [])


# ------------------------------------------------------------ drafts


def test_drafts_reach_the_watchers_and_never_the_log(make_runtime, paths):
    model = ScriptedModel([
        {"content": "the answer, in pieces", "reasoning": "think", "drip": 0.05},
    ])
    runtime = make_runtime({"q": model})
    sid = send(runtime, "q")["session"]
    token, watcher = runtime.subscribe(sid)
    seen = []
    done = threading.Event()

    def take():
        while not done.is_set():
            seen.extend(watcher.take(0.1))

    reader = threading.Thread(target=take)
    reader.start()
    run_until_idle(runtime)
    done.set()
    reader.join(5)
    runtime.unsubscribe(sid, token)
    drafts = [e["draft"] for e in seen if "draft" in e]
    assert drafts, "no draft came"
    texts = [d["text"] for d in drafts]
    # Each draft holds the reply so far, growing
    assert texts[-1] == "the answer, in pieces"
    assert all(b.startswith(a) for a, b in zip(texts, texts[1:]))
    assert drafts[0]["step"] == 1 and drafts[-1]["reasoning"] == len("think")
    # The reply's record came after its drafts; no draft is in the log
    last_draft = max(i for i, e in enumerate(seen) if "draft" in e)
    assistant = next(
        i
        for i, e in enumerate(seen)
        if "record" in e and entries.has(e["record"].entry, "assistant_reply")
    )
    assert assistant > last_draft
    records = log_of(paths, sid)
    assert "draft" not in kinds(records)
    assert not any("draft" in (r.entry.fields or {}) for r in records)
    # Nothing streams now
    assert runtime.current_draft(sid) is None


def test_a_draft_names_the_calls_begun(make_runtime):
    model = ScriptedModel([bash("echo hi"), {"content": "done"}])
    runtime = make_runtime({"q": model})
    sid = send(runtime, "q")["session"]
    token, watcher = runtime.subscribe(sid)
    run_until_idle(runtime)
    events = watcher.take(0)
    runtime.unsubscribe(sid, token)
    calls = [e["draft"]["calls"] for e in events if "draft" in e]
    assert ["run_command"] in calls


def test_a_watcher_keeps_only_the_newest_draft_queued():
    watcher = Watcher()
    watcher.put({"draft": {"text": "a"}})
    watcher.put({"draft": {"text": "ab"}})
    watcher.put({"record": {"seq": 3}})
    watcher.put({"draft": {"text": "x"}})
    watcher.put({"draft": {"text": "xy"}})
    assert watcher.take(0) == [
        {"draft": {"text": "ab"}}, {"record": {"seq": 3}}, {"draft": {"text": "xy"}},
    ]


def test_watchers_coalesce_signals_and_flush_the_tail_before_a_record(make_runtime):
    runtime = make_runtime({})
    sid = runtime.start_session({"title": "Draft", "source": "test", "mode": "workspace"})
    runtime.state(sid)
    runtime.publish(sid, {"record": timeline.LogRecord(2, entries.make("note"))})
    _, watcher = runtime.subscribe(sid, draft_deltas=True)
    watcher.most = 3
    draft = Draft()
    draft.add_content("prefix")
    runtime.draft(sid, 1, draft)
    assert watcher.take(0) == [
        {"draft": {"step": 1, "text": "prefix", "reasoning": 0, "calls": []}},
    ]
    runtime.draft(sid, 1, draft)
    assert watcher.take(0) == []

    draft.add_reasoning("think")
    draft.call(1)["name"] = "read_file"
    runtime.draft(sid, 1, draft)
    assert watcher.take(0) == [
        {"draft_delta": {"step": 1, "offset": 6, "delta": "",
                         "reasoning": 5, "reasoning_delta": "think", "calls": ["read_file"]}},
    ]
    assert runtime.current_draft(sid)["draft"]["reasoning_text"] == "think"
    assert draft._reasoning is None
    draft.add_reasoning(" 🐈")
    runtime.draft(sid, 1, draft)
    assert watcher.take(0) == [
        {"draft_delta": {"step": 1, "offset": 6, "delta": "",
                         "reasoning": 7, "reasoning_delta": " 🐈", "calls": ["read_file"]}},
    ]
    for _ in range(50):
        draft.add_content("x")
        runtime.draft(sid, 1, draft)
    assert watcher.bye is None and len(watcher.events) == 1
    _, caught_up = runtime.subscribe(sid, draft_deltas=True)
    record = timeline.LogRecord(3, entries.make("note"))
    runtime.appended(sid, record, runtime.log(sid))
    assert runtime.current_draft(sid) is None
    caught_up.after = record.seq
    assert caught_up.take(0) == [{"record": record}]
    replacement = Draft()
    replacement.add_content("next")
    runtime.draft(sid, 1, replacement)
    assert watcher.take(0) == [
        {"draft_delta": {"step": 1, "offset": 6, "delta": "x" * 50,
                         "reasoning": 7, "calls": ["read_file"]}},
        {"record": record},
        {"draft": {"step": 1, "text": "next", "reasoning": 0, "calls": []}},
    ]
    runtime.publish(sid, {"settled": {}})
    runtime.draft(sid, 1, replacement)
    assert watcher.take(0) == [
        {"settled": {}},
        {"draft": {"step": 1, "text": "next", "reasoning": 0, "calls": []}},
    ]
    other = Draft()
    other.add_content("same step again")
    runtime.draft(sid, 1, other)
    assert watcher.take(0)[0]["draft"]["text"] == "same step again"


def test_a_record_can_detach_a_draft_while_its_next_slice_is_prepared(make_runtime, monkeypatch):
    runtime = make_runtime({})
    sid = runtime.start_session({"title": "Draft", "source": "test", "mode": "workspace"})
    state = runtime.state(sid)
    _, watcher = runtime.subscribe(sid, draft_deltas=True)
    draft = Draft()
    draft.add_content("prefix ")
    runtime.draft(sid, 1, draft)
    draft.add_content("tail")
    slicing, resume, appended = threading.Event(), threading.Event(), threading.Event()
    content_since = draft.content_since
    record = timeline.LogRecord(3, entries.make("note"))

    def paused_slice(offset):
        if offset:
            slicing.set()
            assert resume.wait(3)
        return content_since(offset)

    def append_record():
        with state.lock:
            runtime.appended(sid, record, runtime.log(sid))
        appended.set()

    monkeypatch.setattr(draft, "content_since", paused_slice)
    producer = threading.Thread(target=runtime.draft, args=(sid, 1, draft), daemon=True)
    writer = threading.Thread(target=append_record, daemon=True)
    producer.start()
    try:
        assert slicing.wait(3)
        writer.start()
        assert appended.wait(3), "publishing a record waited on the draft buffer"
    finally:
        resume.set()
    producer.join(3)
    writer.join(3)
    assert not producer.is_alive() and not writer.is_alive()
    first, boundary, last = watcher.take(0)
    assert first["draft"]["text"] == "prefix "
    assert boundary == {"record": record}
    assert last["draft"]["text"] == "prefix tail"


@pytest.fixture
def watch_server(paths, monkeypatch):
    """Exercise the real watch protocol over the in-process server's pipes."""
    monkeypatch.setattr(server_module, "DRAFT_EVERY_SECONDS", 0)

    with ExitStack() as running:
        def make(script=()):
            server = running.enter_context(in_process_server(paths, script, monkeypatch))
            return server, connection.Connection(paths)

        yield make


def next_event(read, matches):
    while raw := read():
        event = json.loads(raw)
        assert event.get("ok") is not False, event
        if matches(event):
            return raw, event
    pytest.fail("the watch ended before the expected event")


def is_draft(event):
    return "draft" in event or "draft_delta" in event


def is_reply(event):
    return entry_type(event.get("record")) == "chat/assistant_reply"


@contextmanager
def watch_lines(connection, session, *, protocol=None, fields=None):
    if protocol is None:
        watch = connection.watch(session, **(fields or {}))
    else:
        watch = connection.stream({
            "message": "session/watch", "session": session,
            "protocol": protocol, **(fields or {}),
        })
    lines = queue.SimpleQueue()

    def receive():
        for line in watch.stream:
            lines.put(line.encode())
        lines.put(b"")

    worker = threading.Thread(target=receive, daemon=True)
    with watch:
        worker.start()
        try:
            yield lambda: lines.get(timeout=5)
        finally:
            watch.conn.shutdown(socket.SHUT_WR)
            worker.join(3)
            assert not worker.is_alive()


@contextmanager
def sse_lines(connection, session):
    payloads = queue.Queue()
    disconnected = threading.Event()

    def ping():
        if disconnected.is_set():
            raise BrokenPipeError

    def write(kind, event):
        ping()
        assert kind != "asleep", event
        if kind == "session":
            with io.BytesIO() as output:
                door.Handler.write_event(SimpleNamespace(wfile=output), kind, event)
                payloads.put(output.getvalue().split(b"\n")[1].removeprefix(b"data: "))
            if is_reply(event):
                raise BrokenPipeError

    handler = SimpleNamespace(
        server=SimpleNamespace(connection=lambda *, wake: connection),
        write_event=write, write_ping=ping,
    )
    stream = door.Stream(handler, session, 0)
    worker = threading.Thread(target=stream.run, daemon=True)
    worker.start()
    try:
        yield lambda: payloads.get(timeout=5)
    finally:
        disconnected.set()
        worker.join(3)
        assert not worker.is_alive()


@pytest.mark.parametrize("open_watch", [watch_lines, sse_lines], ids=["protocol", "sse"])
def test_each_streaming_chunk_costs_only_its_wire_bytes(watch_server, monkeypatch, open_watch):
    chunks = [f"{index:04d} 🐈" + "x" * 154 for index in range(200)]
    server, client = watch_server([{"raw_content": chunks}])
    runtime = server.runtime
    sid = runtime.start_session({"title": "Answer", "source": "test", "mode": "workspace"})
    next_chunk = threading.Semaphore(0)
    publish = runtime.draft
    published_length = 0
    monkeypatch.setattr(door, "PING_SECONDS", 0.1)

    def paced_draft(sid, step, draft):
        nonlocal published_length
        publish(sid, step, draft)
        if draft.content_length > published_length:
            published_length = draft.content_length
            assert next_chunk.acquire(timeout=5), "the watch did not read the draft"

    monkeypatch.setattr(runtime, "draft", paced_draft)
    try:
        with open_watch(client, sid) as read:
            send(runtime, "answer", session=sid)
            size = 0
            assembled = ""
            for index, chunk in enumerate(chunks):
                raw, event = next_event(read, is_draft)
                size += len(raw)
                if index == 0:
                    assert event["draft"]["text"] == chunk
                    assembled = event["draft"]["text"]
                else:
                    delta = event["draft_delta"]
                    assert delta["step"] == 1 and delta["offset"] == len(assembled)
                    assert delta["delta"] == chunk
                    assembled += delta["delta"]
                next_chunk.release()
            _, event = next_event(read, lambda event: is_draft(event) or is_reply(event))
            assert is_reply(event)
            final = assistant_text(event["record"]).encode()
            assert assembled.encode() == final == "".join(chunks).encode()
            assert size < 2 * len(final), (size, len(final))
    finally:
        next_chunk.release(len(chunks))
    assert runtime.wait(timeout=5)


def test_a_watch_seeds_its_cursor_across_the_opening_snapshot_race(watch_server, monkeypatch):
    server, client = watch_server()
    runtime = server.runtime
    sid = runtime.start_session({"title": "Late watch", "source": "test", "mode": "workspace"})
    draft = Draft()
    subscribe = runtime.subscribe
    send_event = server.send_event

    def append(text):
        draft.add_content(text)
        runtime.draft(sid, 1, draft)

    def subscribed(*args, **kwargs):
        watched = subscribe(*args, **kwargs)
        append("middle ")
        return watched

    def send_while_streaming(conn, name, event, protocol):
        if "draft" in event:
            append("tail")
        send_event(conn, name, event, protocol)

    monkeypatch.setattr(runtime, "subscribe", subscribed)
    monkeypatch.setattr(server, "send_event", send_while_streaming)
    append("🐈 prefix ")
    with watch_lines(client, sid) as read:
        _, first = next_event(read, is_draft)
        _, second = next_event(read, is_draft)
        snapshot, delta = first["draft"], second["draft_delta"]
        assert snapshot["text"] == "🐈 prefix middle "
        assert delta["offset"] == len(snapshot["text"])
        assert snapshot["text"] + delta["delta"] == draft.content == "🐈 prefix middle tail"


@pytest.mark.parametrize("protocol", [8, 9, 10, 11, 12, 13])
def test_old_watch_fails_before_sending_any_draft(watch_server, protocol):
    server, client = watch_server()
    sid = server.runtime.start_session({"title": "Old watch", "source": "test", "mode": "workspace"})
    with watch_lines(client, sid, protocol=protocol) as read:
        error = json.loads(read())
        assert not error["ok"] and "protocols 15 to 15" in error["error"]


@pytest.mark.parametrize("invalid", [0, 1, None, "true"])
def test_a_watch_refuses_a_non_boolean_delta_request(watch_server, invalid):
    server, client = watch_server()
    sid = server.runtime.start_session({"title": "Watch", "source": "test", "mode": "workspace"})
    with watch_lines(client, sid, fields={"draft_deltas": invalid}) as read:
        assert json.loads(read()) == {"ok": False, "error": "draft_deltas is true or false"}


def test_a_late_watch_gets_the_draft_so_far_and_a_record_ends_it(
    make_runtime, monkeypatch
):
    # The reply stalls after its first piece, so the draft stands a while;
    # the terminal error ends the draft without replaying the request
    monkeypatch.setitem(settings.DEFAULTS, "model_silence_seconds", 0.5)
    model = ScriptedModel([{"raw_content": ["half a", "nd half"],
                            "stall_after": 1},
                           {"content": "whole"}])
    runtime = make_runtime({"q": model})
    sid = send(runtime, "q")["session"]
    runtime.start()
    deadline = time.monotonic() + 5
    while runtime.current_draft(sid) is None:
        assert time.monotonic() < deadline, "no draft came"
        time.sleep(0.02)
    live = runtime.current_draft(sid)["draft"]
    assert live["text"] == "half a"
    assert "content" not in live
    assert "reply" not in live
    assert runtime.wait(timeout=10)
    assert runtime.current_draft(sid) is None
    records = log_of(runtime.paths, sid)
    assert "sessions/retry" not in kinds(records)
    assert len(model.calls) == 1
    assert records[-1].entry.get("outcome") == "model_error"
    assert not records[-1].entry.get("answer")
