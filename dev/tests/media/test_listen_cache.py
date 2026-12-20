"""Offline tests for Listen caching, Auto-speak deduplication, active-turn
cache persistence, replay, and fork preservation."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import json
import socket
import threading
import time

import httpx2
import pytest


from credential_fixtures import utility_service

import assembly
from components.attachments.service import AttachmentsService
from components.media.auto_speak import sections
from components.media.entries import SPEECH_CACHE_TYPE, make_speech_cache_entry
from components.media.service import MediaService
from components.model.apis.tts import DeepSeekSpeech, pcm16_to_wav
from core import attribution, entries, timeline
from dev.evalkit.scripted import ScriptedModel
from paths import Paths
from server.runtime import Message, Runtime
from server.server import Server
from server.services import Principal, Refused
from sessions.log import Log, write_copy
from helpers import entry_records
import settings


pytestmark = pytest.mark.usefixtures("discovered")


def _make_runtime(tmp_path, scripted_model, *, tts_handler, auto_speak="off"):
    home = Paths(tmp_path / "zero")
    workspace = tmp_path / "ws"
    workspace.mkdir()
    wav = pcm16_to_wav(b"\x02\x00" * 200, sample_rate=24000)
    ds_tts = utility_service(
        "deepseek",
        "DeepSeek",
        DeepSeekSpeech.endpoint("https://api.deepseek.com"),
        DeepSeekSpeech,
        None,
        "ds-key",
    )

    def fake_handler(request):
        return tts_handler(request, wav)

    cfg = {
        **settings.DEFAULTS,
        "model": "deepseek/swift",
        "tts_service": "auto",
        "auto_speak": auto_speak,
    }
    att_svc = AttachmentsService()
    media_svc = MediaService(
        transport=httpx2.MockTransport(fake_handler),
        tts_services_provider=lambda: {"deepseek": ds_tts},
    )

    def make_session(sid, info, log=None, ask=None):
        return assembly.server_session(
            home,
            sid,
            info,
            log=log,
            config=lambda: cfg,
            client=scripted_model,
            instructions=None,
        )

    runtime = Runtime(
        home,
        make_session,
        modes=["workspace"],
        services=(att_svc, media_svc),
        model="deepseek/swift",
        mode="workspace",
        config=lambda: cfg,
    )
    runtime.start()
    return runtime, workspace, media_svc


def test_auto_speak_setting_is_choice_not_bool():
    setting = next(s for s in settings.SETTINGS if s.name == "auto_speak")
    assert setting.kind == "choice"
    assert setting.choices == ("off", "on")
    assert setting.default == "off"
    assert setting.switchable is True
    assert setting.shown is True


def _saved_session(runtime, workspace, *, auto_speak="off", text="A saved reply."):
    sid = "saved-speech"
    log = runtime.log(sid)
    records = [
        {
            "seq": 1, "type": "session", "mode": "workspace",
            "model": "deepseek/swift", "system_prompt": "Saved prompt",
            "settings": {"workspace": str(workspace), "auto_speak": auto_speak},
        },
        {"seq": 2, "type": "user", "inbox": "old", "source": "cli", "text": "Hello"},
        {"seq": 3, "type": "assistant", "finish_reason": "stop", "prompt_tokens": 100,
         "message": {"role": "assistant", "content": text}},
        {"seq": 4, "type": "turn_end", "inbox": "old", "outcome": "answered"},
    ]
    write_copy(log.path, entry_records(records))
    original = log.path.read_bytes()
    runtime.adopt_logs()
    assert runtime.store.session(sid)["workspace"] == str(workspace)
    assert log.first_record().log_format == timeline.LOG_FORMAT
    return sid, log.path, original


def test_speech_cache_timestamp_uses_local_offset_and_second_precision(monkeypatch):
    try:
        with monkeypatch.context() as zone:
            zone.setenv("TZ", "America/Toronto")
            time.tzset()
            entry = make_speech_cache_entry(
                reply_entry_id="reply", text_sha256="a" * 64, server="deepseek",
                model="", voice="stella", attachment_id="audio",
                media_type="audio/wav", size_bytes=64,
            )
            stamp = datetime.fromisoformat(entry.created_at)
            assert stamp.utcoffset() == datetime.now().astimezone().utcoffset()
            assert stamp.utcoffset().total_seconds() in (-18_000, -14_400)
            assert stamp.microsecond == 0
            assert entry.created_at == stamp.isoformat(timespec="seconds")
    finally:
        time.tzset()


def test_listen_and_auto_speak_share_one_charge_on_an_idle_session(
    tmp_path, monkeypatch,
):
    release_tts = threading.Event()
    tts_started = threading.Event()
    calls = []

    def handler(request, wav):
        calls.append(json.loads(request.content))
        tts_started.set()
        assert release_tts.wait(timeout=2)
        return httpx2.Response(200, content=wav, headers={"content-type": "audio/wav"})

    runtime, workspace, service = _make_runtime(
        tmp_path, ScriptedModel([]), tts_handler=handler,
    )
    try:
        sid, path, original = _saved_session(runtime, workspace, auto_speak="on")
        published = []
        appended = runtime.appended

        def on_append(session_id, record, log):
            published.append((session_id, record))
            assert log.lock.held
            appended(session_id, record, log)

        monkeypatch.setattr(runtime, "appended", on_append)
        service.turn_ended(sid, "answered")
        assert tts_started.wait(timeout=2)
        assert Log(path).first_record().log_format == timeline.LOG_FORMAT
        assert path.read_bytes().startswith(original)
        assert runtime.state(sid).harness is None
        lock = runtime.session_lock(sid)
        lock.acquire()
        lock.release()

        request = {"session": sid, "reply_entry_id": "record-3"}
        with ThreadPoolExecutor(max_workers=1) as pool:
            listen = pool.submit(service.speech_synthesize, request)
            try:
                release_tts.set()
                assert listen.result(timeout=2)["cached"] is True
            finally:
                release_tts.set()
        lock.acquire()
        try:
            again = service.speech_synthesize(request)
        finally:
            lock.release()
        assert again["cached"] is True and again["reply_entry_id"] == "record-3"
        assert len(calls) == 1 and calls[0]["text"] == "A saved reply."
        cache, = (record.entry for record in runtime.read_branch(sid)
                  if record.entry.type == SPEECH_CACHE_TYPE)
        assert cache.get("auto_speak") is True
        assert cache.get("reply_entry_id") == "record-3"
        assert [(session_id, record.entry) for session_id, record in published] == [
            (sid, cache),
        ]
    finally:
        release_tts.set()
        runtime.stop()


@pytest.mark.parametrize(
    "failure, explanation",
    [
        ("newer", "written by a newer ZERO"),
        ("older", "older format"),
        ("busy", "Session is in use by another ZERO server"),
    ],
)
def test_listen_refuses_unwritable_logs_before_tts(tmp_path, failure, explanation):
    def handler(request, wav):
        pytest.fail("TTS must wait until the session has a writable log")

    runtime, workspace, service = _make_runtime(
        tmp_path, ScriptedModel([]), tts_handler=handler,
    )
    lock = None
    try:
        sid, path, original = _saved_session(runtime, workspace)
        expected = original
        current_marker = f'"format": {timeline.LOG_FORMAT}'.encode()
        if failure == "newer":
            expected = original.replace(
                current_marker, f'"format": {timeline.LOG_FORMAT + 1}'.encode(), 1,
            )
            path.write_bytes(expected)
        elif failure == "older":
            expected = original.replace(current_marker, b'"format": 8', 1)
            path.write_bytes(expected)
        else:
            lock = runtime.session_lock(sid)
            lock.acquire()

        with pytest.raises(Refused, match=explanation):
            service.speech_synthesize({"session": sid, "reply_entry_id": "record-3"})
        assert path.read_bytes() == expected
    finally:
        if lock is not None:
            lock.release()
        runtime.stop()


def test_listen_checks_append_permissions_on_an_existing_current_log(tmp_path):
    calls = []

    def handler(request, wav):
        calls.append(request)
        return httpx2.Response(200, content=wav, headers={"content-type": "audio/wav"})

    runtime, workspace, service = _make_runtime(
        tmp_path, ScriptedModel([{"content": "Read this."}]), tts_handler=handler,
    )
    try:
        sid = runtime.admit(
            Message("request", "Read this", source="cli", workspace=str(workspace))
        )["session"]
        assert runtime.wait(timeout=2)
        path = runtime.log(sid).path
        assert Log(path).first_record().log_format == timeline.LOG_FORMAT
        original = path.read_bytes()
        path.chmod(0o444)
        try:
            with pytest.raises(Refused, match="could not be opened for append"):
                service.speech_synthesize({"session": sid})
            assert path.read_bytes() == original
            assert calls == []
            assert not runtime.store.query("SELECT id FROM attachments")
        finally:
            path.chmod(0o600)
    finally:
        runtime.stop()


def test_listen_waits_for_the_runner_to_open_its_writer(
    tmp_path, monkeypatch,
):
    building_harness = threading.Event()
    release_harness = threading.Event()
    writer_requested = threading.Event()
    turn_started = threading.Event()
    release_turn = threading.Event()
    calls = []
    cache_writers = []

    class BlockingModel(ScriptedModel):
        def take(self, *args, **kwargs):
            turn_started.set()
            assert release_turn.wait(timeout=2)
            return super().take(*args, **kwargs)

    def handler(request, wav):
        calls.append(request)
        assert turn_started.wait(timeout=2)
        return httpx2.Response(200, content=wav, headers={"content-type": "audio/wav"})

    runtime, workspace, service = _make_runtime(
        tmp_path, BlockingModel([{"content": "New reply."}]), tts_handler=handler,
    )
    try:
        sid, path, original = _saved_session(runtime, workspace)
        make_session = runtime.make_session
        prepare = runtime.prepare_side_writer
        append = Log.append

        def build_harness(*args, **kwargs):
            building_harness.set()
            assert release_harness.wait(timeout=2)
            return make_session(*args, **kwargs)

        def prepare_writer(*args, **kwargs):
            writer_requested.set()
            return prepare(*args, **kwargs)

        def append_entry(log, entry, **fields):
            if getattr(entry, "type", None) == SPEECH_CACHE_TYPE:
                cache_writers.append(log)
            return append(log, entry, **fields)

        monkeypatch.setattr(runtime, "make_session", build_harness)
        monkeypatch.setattr(runtime, "prepare_side_writer", prepare_writer)
        monkeypatch.setattr(Log, "append", append_entry)
        runtime.admit(Message("next", "Next", session=sid, source="cli"))
        assert building_harness.wait(timeout=2)
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(service.speech_synthesize, {
                "session": sid, "reply_entry_id": "record-3",
            })
            try:
                assert writer_requested.wait(timeout=2)
                assert not calls and not pending.done()
                release_harness.set()
                assert pending.result(timeout=2)["cached"] is False
                assert len(calls) == 1
                assert cache_writers == [runtime.state(sid).harness.log]
            finally:
                release_harness.set()
                release_turn.set()
        assert runtime.wait(timeout=2)
        assert path.read_bytes().startswith(original)
    finally:
        release_harness.set()
        release_turn.set()
        runtime.stop()


def test_listen_deduplication_cache_and_fork_preservation(tmp_path):
    synth_calls = 0
    gate = threading.Event()
    entered = threading.Event()

    def tts_handler(request, wav):
        nonlocal synth_calls
        synth_calls += 1
        entered.set()
        gate.wait(timeout=5.0)
        return httpx2.Response(
            200, content=wav, headers={"content-type": "audio/wav"},
        )

    model = ScriptedModel([{"content": "Hello from ZERO."}])
    runtime, ws, media_svc = _make_runtime(tmp_path, model, tts_handler=tts_handler)
    try:
        ack = runtime.admit(Message("m1", "Say hi", source="cli", workspace=str(ws)))
        sid = ack["session"]
        assert runtime.wait(timeout=10)

        results = []

        def call_listen():
            results.append(media_svc.speech_synthesize({"session": sid}))

        t1 = threading.Thread(target=call_listen)
        t2 = threading.Thread(target=call_listen)
        t1.start()
        assert entered.wait(timeout=5.0)
        t2.start()
        time.sleep(0.05)
        gate.set()
        t1.join(timeout=5.0)
        t2.join(timeout=5.0)

        assert len(results) == 2
        assert synth_calls == 1
        assert results[0]["attachment_id"] == results[1]["attachment_id"]
        assert {r["cached"] for r in results} == {False, True}

        # Non-model-visible timeline cache entry is written.
        branch = runtime.read_branch(sid)
        caches = [r for r in branch if r.entry.type == SPEECH_CACHE_TYPE]
        assert len(caches) == 1
        assert not entries.has(caches[0].entry, "model_visible")

        # Subsequent call hits timeline cache without calling TTS again.
        third = media_svc.speech_synthesize({"session": sid})
        assert third["cached"] is True
        assert third["attachment_id"] == results[0]["attachment_id"]
        assert synth_calls == 1

        # Fork preserves the cached speech audio and hits cache with zero synthesis!
        forked = runtime.fork(sid, None, "cli")
        child_sid = forked["session"]["id"]
        child_listen = media_svc.speech_synthesize({"session": child_sid})
        assert child_listen["cached"] is True
        assert child_listen["attachment_id"] == results[0]["attachment_id"]
        assert synth_calls == 1
    finally:
        runtime.stop()


def test_auto_speak_and_listen_deduplicate_and_work_during_active_turn(tmp_path):
    synth_calls = 0
    release_tts = threading.Event()
    tts_started = threading.Event()

    def tts_handler(request, wav):
        nonlocal synth_calls
        synth_calls += 1
        tts_started.set()
        release_tts.wait(timeout=5.0)
        return httpx2.Response(
            200, content=wav, headers={"content-type": "audio/wav"},
        )

    turn2_hold = threading.Event()
    turn2_in = threading.Event()

    class BlockingModel(ScriptedModel):
        def take(self, *args, **kwargs):
            if len(self.calls) == 1:
                turn2_in.set()
                turn2_hold.wait(timeout=5.0)
            return super().take(*args, **kwargs)

    model = BlockingModel([
        {"content": "First spoken reply."},
        {"content": "Second reply."},
    ])
    runtime, ws, media_svc = _make_runtime(
        tmp_path, model, tts_handler=tts_handler, auto_speak="on",
    )
    try:
        ack = runtime.admit(Message("m1", "First", source="cli", workspace=str(ws)))
        sid = ack["session"]
        assert runtime.wait(timeout=10)
        # Auto-speak automatically started in the background for Turn 1!
        assert tts_started.wait(timeout=5.0)

        # Start Turn 2 while Turn 1's TTS synthesis is STILL in flight!
        runtime.admit(Message("m2", "Second", session=sid, source="cli"))
        assert turn2_in.wait(timeout=5.0)

        # User clicks Listen for Turn 1 while Auto-speak is in flight AND Turn 2 runs.
        branch1 = runtime.read_branch(sid)
        reply1_id = next(
            r.entry.id for r in branch1 if r.entry.type == "chat/assistant_reply"
        )
        listen_res = {}

        def do_listen():
            listen_res["reply"] = media_svc.speech_synthesize({
                "session": sid, "reply_entry_id": reply1_id,
            })

        lt = threading.Thread(target=do_listen)
        lt.start()
        time.sleep(0.05)
        release_tts.set()
        lt.join(timeout=5.0)

        # Zero double synthesis, AND cache entry persisted cleanly during running turn!
        assert synth_calls == 1
        assert listen_res["reply"]["ok"] is True
        assert listen_res["reply"]["cached"] is True

        # Unblock Turn 2 and let it finish cleanly.
        turn2_hold.set()
        assert runtime.wait(timeout=10)
    finally:
        turn2_hold.set()
        release_tts.set()
        runtime.stop()


def test_concurrent_active_turn_and_side_record_publish_monotonic_seq(tmp_path):
    """Concurrent Log.append calls (turn runner + side record) must publish
    strictly monotonic record.seq values to on_append/watchers."""
    published_seqs = []
    pub_lock = threading.Lock()
    first_in_callback = threading.Event()
    release_callback = threading.Event()
    entered_once = False

    def on_append(record):
        nonlocal entered_once
        with pub_lock:
            is_first = not entered_once
            if is_first:
                entered_once = True
        if is_first:
            first_in_callback.set()
            release_callback.wait(timeout=5.0)
        with pub_lock:
            published_seqs.append(record.seq)

    log = Log(tmp_path / "race.jsonl", on_append=on_append)
    errors = []

    def append_turn_entries():
        try:
            for i in range(15):
                log.append("note", kind="status", text=f"turn-{i}")
        except Exception as exc:
            errors.append(exc)

    def append_side_entries():
        try:
            assert first_in_callback.wait(timeout=5.0)
            for i in range(15):
                entry = make_speech_cache_entry(
                    reply_entry_id=f"rep-{i}",
                    text_sha256="a" * 64,
                    server="deepseek",
                    model="",
                    voice="stella",
                    attachment_id=f"att_{i}",
                    media_type="audio/wav",
                    size_bytes=64,
                )
                log.append(entry)
        except Exception as exc:
            errors.append(exc)

    t_turn = threading.Thread(target=append_turn_entries)
    t_side = threading.Thread(target=append_side_entries)
    t_turn.start()
    t_side.start()
    assert first_in_callback.wait(timeout=5.0)
    # Give the side thread time to contend on _append_lock before releasing.
    time.sleep(0.03)
    release_callback.set()
    t_turn.join(timeout=5.0)
    t_side.join(timeout=5.0)

    assert not errors
    assert published_seqs == list(range(1, 31))
    assert [r.seq for r in log.records()] == list(range(1, 31))


def test_auto_speak_starts_with_prose_not_the_table_or_command():
    prose = """# **Ready.** [One](https://example.net) more thing.

```bash
sleep 20
```

Item | Time
--- | ---
step | 1

- Last step
- Go!

~~~
unclosed
"""
    assert list(sections(prose)) == ["Ready.", "One more thing. Last step Go!"]
    assert list(sections("```\nunclosed")) == []
    words = "word " * 500
    lead, *rest = sections(words)
    assert len(lead) <= 160 and max(map(len, rest)) <= 480
    assert " ".join([lead, *rest]) == words.strip()


@pytest.mark.parametrize("cancel", [True, False])
def test_auto_speak_publishes_the_lead_before_finishing_and_honours_stop(tmp_path, monkeypatch, cancel):
    second = threading.Event()
    proceed = threading.Event()
    calls = []
    events = []

    def handler(request, wav):
        calls.append(json.loads(request.content)["text"])
        if len(calls) == 2:
            second.set()
            assert proceed.wait(timeout=5)
        return httpx2.Response(200, content=wav, headers={"content-type": "audio/wav"})

    runtime, workspace, service = _make_runtime(tmp_path, ScriptedModel([]), tts_handler=handler)
    publish = runtime.publish

    def capture(sid, event, **kwargs):
        if "auto_speak" in event:
            events.append(event["auto_speak"])
        publish(sid, event, **kwargs)

    monkeypatch.setattr(runtime, "publish", capture)
    try:
        text = "All done. " + "Learn more. " * 38 + "\n\nOnly when you want it, here is the next section."
        sid, _, _ = _saved_session(runtime, workspace, auto_speak="on", text=text)
        service.turn_ended(sid, "answered")
        assert second.wait(timeout=3)
        assert calls[0] == "All done."
        assert [event["phase"] for event in events] == ["preparing", "audio"]
        assert events[0]["turn_seq"] == 2 and events[1]["attachment_id"]
        stop = {"session": sid, "reply_entry_id": "record-3"}
        human = Principal(actor=attribution.DEFAULT_USER_ACTOR)
        with pytest.raises(Refused, match="Only the user"):
            service.speech_stop(stop, Principal())
        assert not service.speech_stop(dict(stop, reply_entry_id="older"), human)["stopped"]
        if cancel:
            assert service.speech_stop(stop, human)["stopped"]
        proceed.set()
        end = time.monotonic() + 3
        while service.busy_with() and time.monotonic() < end:
            time.sleep(0.01)
        assert not service.busy_with()
        if cancel:
            assert len(calls) == 2
            assert [event["phase"] for event in events] == ["preparing", "audio", "stopped"]
        else:
            assert len(calls) == 3
            assert [event["phase"] for event in events] == ["preparing", "audio", "audio", "audio", "finished"]
    finally:
        proceed.set()
        runtime.stop()


@pytest.mark.parametrize("watch", ["late", "caught_up", "expired", "overflow"])
def test_only_the_creators_first_watch_can_receive_early_live_sections(tmp_path, monkeypatch, watch):
    from server import watchers

    runtime, workspace, _ = _make_runtime(tmp_path, ScriptedModel([]), tts_handler=None)
    try:
        sid, _, _ = _saved_session(runtime, workspace)
        runtime.state(sid)
        if watch == "expired":
            monkeypatch.setattr(watchers, "FIRST_WATCH_SECONDS", 0)
        if watch == "overflow":
            monkeypatch.setattr(watchers, "FIRST_WATCH_MAX", 1)
        events = [{"auto_speak": {"phase": phase}} for phase in ("preparing", "audio", "finished")]
        for event in events:
            runtime.publish(sid, event, turn_seq=2)
        token, reader = runtime.subscribe(sid, after=2 if watch == "caught_up" else 0)
        assert reader.take(0) == (events if watch == "late" else [])
        runtime.unsubscribe(sid, token)
        token, reopened = runtime.subscribe(sid)
        assert reopened.take(0) == []
        runtime.unsubscribe(sid, token)
    finally:
        runtime.stop()


@pytest.mark.parametrize("block", [
    "> ```py\n> print('Code')\n> ```",
    "> | A | B |\n> |---|---|\n> | 1 | 2 |",
    "> 1. - ~~~py\n>      hidden\n>      ~~~",
    "- > > A | B\n  > > --- | ---\n  > > 1 | 2",
    ">     print('indented')",
    "  -     print('indented')",
])
def test_auto_speak_recognizes_quoted_and_listed_blocks_before_prose(block):
    assert list(sections(f"Before.\n{block}\nAfter.")) == ["Before.", "After."]
    assert list(sections("> 1. - **Read this.**")) == ["Read this."]


@pytest.mark.parametrize("block", [
    "```text\n> ```\nThis line is code.\n```",
    "```text\n- ```\nThis line is code.\n````",
    "> ```text\n> > ```\n> This line is code.\n>```",
    "> 1. - ~~~text\n>      > ~~~\n>      This line is code.\n>      ~~~~",
    "- > ```text\n  > - ```\n  > This line is code.\n  > ```",
    "````text\n```\n~~~~\n    ````\nThis line is code.\n````",
])
def test_auto_speak_closes_fences_only_in_the_opening_container(block):
    assert list(sections(f"Before.\n{block}\nAfter.")) == ["Before.", "After."]


@pytest.mark.parametrize("watch", ["left", "reopened", "other_listener", "first_watch"])
def test_session_switch_before_preparing_cancels_only_abandoned_synthesis(tmp_path, monkeypatch, watch):
    runtime, workspace, service = _make_runtime(tmp_path, ScriptedModel([]), tts_handler=None)
    preparing, proceed = threading.Event(), threading.Event()
    requests, phases, subscriptions = [], [], []
    publish = runtime.publish

    def capture(sid, event, **kwargs):
        publish(sid, event, **kwargs)
        if "auto_speak" in event:
            phases.append(event["auto_speak"]["phase"])
            if phases[-1] == "preparing":
                preparing.set()
                assert proceed.wait(timeout=5)

    def synthesize(sid, reply_id, part, *args, **kwargs):
        requests.append(len(part))
        return {"attachment_id": "voice", "media_type": "audio/wav"}

    monkeypatch.setattr(runtime, "publish", capture)
    monkeypatch.setattr(service, "_speak_reply", synthesize)
    try:
        text = "Lead. " + ("word " * 210).strip()
        assert list(map(len, sections(text))) == [5, 479, 479, 89]
        sid, _, _ = _saved_session(runtime, workspace, auto_speak="on", text=text)
        if watch != "first_watch":
            subscriptions.append(runtime.subscribe(sid)[0])
        if watch == "other_listener":
            subscriptions.append(runtime.subscribe(sid)[0])
        service.turn_ended(sid, "answered")
        assert preparing.wait(timeout=3)
        if subscriptions:
            runtime.unsubscribe(sid, subscriptions.pop(0))
        if watch in ("reopened", "first_watch"):
            token, reader = runtime.subscribe(sid)
            subscriptions.append(token)
            assert bool(reader.take(0)) == (watch == "first_watch")
        proceed.set()
        end = time.monotonic() + 3
        while service.busy_with() and time.monotonic() < end:
            time.sleep(0.01)
        assert not service.busy_with()
        if watch in ("other_listener", "first_watch"):
            assert requests == [5, 479, 479, 89]
            assert phases == ["preparing", *["audio"] * 4, "finished"]
        else:
            assert not requests
            assert phases == ["preparing"]
    finally:
        proceed.set()
        for token in subscriptions:
            runtime.unsubscribe(sid, token)
        runtime.stop()


def _await_silence(service):
    end = time.monotonic() + 3
    while service.busy_with() and time.monotonic() < end:
        time.sleep(0.005)
    assert not service.busy_with()


def test_disconnected_watch_is_gone_before_an_answer_25ms_later(tmp_path, monkeypatch):
    runtime, workspace, service = _make_runtime(tmp_path, ScriptedModel([]), tts_handler=None)
    calls = []
    monkeypatch.setattr(service, "_speak_reply", lambda *args, **kwargs: calls.append(args[2]))
    try:
        sid, _, _ = _saved_session(runtime, workspace, auto_speak="on", text="Lead.")
        server = Server(runtime, runtime.paths)
        conn, browser = socket.socketpair()
        with conn, ThreadPoolExecutor(max_workers=1) as pool, browser:
            browser.settimeout(3)
            watch = pool.submit(server.watch, conn, {"session": sid, "after": 4})
            with browser.makefile("rb") as events:
                while "settled" not in json.loads(events.readline()):
                    pass
            listening = runtime.watcher_hub.live_audience(sid, 2)
            assert listening()
            browser.close()
            assert conn.recv(1) == b""
            time.sleep(0.025)
            eligible = listening()
            service.turn_ended(sid, "answered")
            _await_silence(service)
            assert calls == []
            assert not eligible
            watch.result(timeout=0.1)
            assert not runtime.state(sid).watchers
    finally:
        runtime.stop()


def test_auto_speak_rechecks_listeners_after_cache_writer_preparation(tmp_path, monkeypatch):
    calls, prepared = [], []

    def handler(request, wav):
        calls.append((len(runtime.state(sid).watchers), listening(), json.loads(request.content)["text"]))
        return httpx2.Response(200, content=wav, headers={"content-type": "audio/wav"})

    runtime, workspace, service = _make_runtime(tmp_path, ScriptedModel([]), tts_handler=handler)
    try:
        sid, _, _ = _saved_session(runtime, workspace, auto_speak="on", text="Lead.")
        token, _ = runtime.subscribe(sid)
        listening = runtime.watcher_hub.live_audience(sid, 2)
        prepare = runtime.prepare_side_writer

        def prepare_and_leave(session):
            prepare(session)
            runtime.unsubscribe(session, token)
            prepared.append((len(runtime.state(session).watchers), listening()))

        monkeypatch.setattr(runtime, "prepare_side_writer", prepare_and_leave)
        service.turn_ended(sid, "answered")
        _await_silence(service)
        assert prepared == [(0, False)]
        assert calls == []
        assert not any(r.entry.type == SPEECH_CACHE_TYPE for r in runtime.read_branch(sid))
        # An explicit Listen still owns its request in the absence of a watch.
        assert service.speech_synthesize({"session": sid})["ok"]
        assert calls == [(0, False, "Lead.")]
    finally:
        runtime.stop()


def test_listen_waiting_on_abandoned_narration_claims_the_synthesis(tmp_path, monkeypatch):
    preparing, joined = threading.Event(), threading.Event()
    calls = []

    def handler(request, wav):
        calls.append(json.loads(request.content)["text"])
        return httpx2.Response(200, content=wav, headers={"content-type": "audio/wav"})

    runtime, workspace, service = _make_runtime(tmp_path, ScriptedModel([]), tts_handler=handler)
    try:
        sid, _, _ = _saved_session(runtime, workspace, auto_speak="on", text="Lead.")
        token, _ = runtime.subscribe(sid)
        prepare = runtime.prepare_side_writer

        def prepare_together(session):
            prepare(session)
            if not preparing.is_set():
                claim, = service.speech._inflight.values()
                wait = claim.result

                def listen_waits():
                    joined.set()
                    return wait(timeout=3)

                monkeypatch.setattr(claim, "result", listen_waits)
                preparing.set()
                assert joined.wait(timeout=3)
                runtime.unsubscribe(session, token)

        monkeypatch.setattr(runtime, "prepare_side_writer", prepare_together)
        service.turn_ended(sid, "answered")
        assert preparing.wait(timeout=3)
        assert service.speech_synthesize({"session": sid})["cached"] is False
        _await_silence(service)
        assert joined.is_set() and calls == ["Lead."]
        cache, = (r.entry for r in runtime.read_branch(sid) if r.entry.type == SPEECH_CACHE_TYPE)
        assert not cache.get("auto_speak")
    finally:
        joined.set()
        runtime.stop()
