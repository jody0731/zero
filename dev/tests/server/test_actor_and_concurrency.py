"""Shared-timeline Actor boundary, 403 requires_user (socket + HTTP door),
live & replay speaker attribution, atomic expected_seq (queued-before-log +
MessageReplies pre-claim), and monotonic summary_revision ABA watch delivery."""

import http.client
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

import assembly
from apps.http_door import door as http_door, guard
from apps.mcp.server import stdio_actor_from_client_info
from client.connection import Connection
from core import attribution, entries, replay, timeline
from core.asking import PARK
from dev.evalkit.scripted import ScriptedModel
from helpers import attach_ask_when, bash, unsent
from protocol import messages, version
from server.main import build_runtime
from server.server import Server
from server.services import Principal, Refused
from sessions.log import Log
from test_park import FakeConsent, go
from test_runtime import run_until_idle, send


def _wait_for(predicate, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


def test_fail_closed_principal_and_actor_spoof_rejection(make_runtime, paths):
    """Principal() defaults fail-closed to non-user; non-user sources cannot claim user actor."""
    default_principal = Principal()
    assert default_principal.actor == attribution.UNKNOWN_CALLER_ACTOR
    assert not attribution.is_user_actor(default_principal.actor)

    runtime = make_runtime({"hello": ScriptedModel([{"content": "ok"}])})
    server = Server(runtime, paths)
    try:
        # MCP caller trying to spoof actor.kind == 'user' must be refused with authorization_refused.
        spoof = server.answer({
            "message": "session/submit",
            "id": "spoof-1",
            "text": "hello",
            "source": "mcp",
            "actor": {"kind": "user", "id": "user", "label": "User"},
        })
        assert spoof["ok"] is False
        assert spoof["code"] == messages.AUTHORIZATION_REFUSED

        # Non-user label attempting to forge '[User]' is disambiguated to 'Caller (User)'.
        for raw in ("user", "User", "  [User]\n", "USER"):
            assert attribution.sanitize_actor_label(raw, kind="caller") == "Caller (User)"

        # Stdio MCP clientInfo sanitization strips control chars/brackets and bounds length <= 64.
        noisy = stdio_actor_from_client_info({
            "clientInfo": {"name": "  [O.N.E.\n\x07] " + "x" * 100},
        })
        assert noisy["kind"] == "caller"
        assert "\n" not in noisy["label"] and "[" not in noisy["label"]
        assert len(noisy["label"]) <= 64

        forged_mcp = stdio_actor_from_client_info({"clientInfo": {"name": "User"}})
        assert forged_mcp["label"] == "Caller (User)"
    finally:
        runtime.stop()
        runtime.store.close()


def test_requires_user_ask_and_credentials_refusal_socket_loop_and_http_403(
    paths, tmp_path, monkeypatch,
):
    """Non-user callers receive code='requires_user' on requires_user asks,
    persistent grant choices, and credentials/answer (before receipt/store writes),
    with core/loop.py defense-in-depth and HTTP 403 via http_door."""
    ws = tmp_path / "ws_auth"
    ws.mkdir()
    models = {
        "q": ScriptedModel([
            bash("echo hi > out.txt"),
            {"content": "Done."},
        ]),
    }

    from components.permissions.asks import Asks
    from core.hooks import Hook

    class RequireUserHook(Hook):
        def before_tool(self, call):
            if call.name == "run_command":
                call.notes["rule"] = {
                    "rule": "require_user_policy",
                    "action": "ask",
                    "reason": "policy",
                    "about": "needs human",
                    "requires_user": True,
                }
            return None

    def session(sid, info, log=None, ask=PARK):
        built = assembly.server_session(
            paths, sid, info, log=log, ask=ask, client=models[info["title"]],
            instructions=None, workspace=ws, workspace_writes=True,
            limits={"model_retry_seconds": 0},
        )
        hooks = built.hooks.hooks
        idx = next(i for i, hook in enumerate(hooks) if isinstance(hook, Asks))
        hooks.insert(idx + 1, RequireUserHook())
        return built

    runtime = build_runtime(
        paths, session, model="scripted", make_consent=lambda _: FakeConsent(),
    )
    server = Server(runtime, paths)
    try:
        sid = send(runtime, "q", mode="workspace", workspace=str(ws))["session"]
        go(runtime)
        ask = runtime.store.open_ask(sid)
        assert ask is not None and ask["requires_user"]

        # 1. Non-user caller answering a requires_user ask gets code='requires_user'.
        mcp_reply = server.answer({
            "message": "session/submit",
            "id": "mcp-ans-1",
            "session": sid,
            "source": "mcp",
            "text": "yes",
            "reply_to": ask["id"],
            "choice": "yes",
        })
        assert mcp_reply["ok"] is False
        assert mcp_reply["code"] == messages.REQUIRES_USER
        assert runtime.store.open_ask(sid)["id"] == ask["id"]

        # 2. core/loop.py Session.reply defense-in-depth rejects non-user actor directly.
        live_session = runtime.harness(sid)
        with pytest.raises(ValueError, match="answer from the user"):
            live_session.reply({
                "ask": ask["id"],
                "text": "yes",
                "yes": True,
                "source": "cli",
                "actor": attribution.Actor("caller", "ext", "Ext").to_dict(),
            })

        # 3. credentials/answer rejects non-user actor BEFORE receipt lookup or custody write.
        cred_service = runtime.services["credentials"]
        touched_store = []
        monkeypatch.setattr(
            cred_service, "make_store",
            lambda *a, **kw: touched_store.append(1),
        )
        cred_reply = server.answer({
            "message": "credentials/answer",
            "session": sid,
            "ask": ask["id"],
            "source": "mcp",
            "values": {"API_KEY": "secret"},
        })
        assert cred_reply["ok"] is False
        assert cred_reply["code"] == messages.REQUIRES_USER
        assert touched_store == []

        # 4. http_door /api/request strips untrusted actor/relayed/token AND returns HTTP 403
        # when the server returns code='requires_user'.
        captured_requests = []

        class FakeConn:
            def reply_to(self, payload, timeout=None):
                captured_requests.append(dict(payload))
                if payload["message"] == "credentials/answer":
                    return {
                        "ok": False,
                        "error": "Answering a credential prompt requires a human user.",
                        "code": messages.REQUIRES_USER,
                    }
                return {"ok": True}

            call = reply_to

        paths.run.mkdir(parents=True, exist_ok=True)
        paths.app_token.write_text("pair-secret")
        door_server = http_door.Door(paths, 0, ensure=lambda: None)
        monkeypatch.setattr(
            door_server,
            "connection",
            lambda _pid=None, *_args, **_kwargs: FakeConn(),
        )
        thread = threading.Thread(target=door_server.serve_forever, daemon=True)
        thread.start()
        try:
            port = door_server.port
            value = door_server.guard.sign_in(guard.sign_in_code("pair-secret")).cookie
            cookie = f"{guard.cookie_name(port)}={value}"
            # First request: untrusted actor/relayed/token stripped & source='web' stamped.
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            body = json.dumps({
                "message": "session/submit",
                "id": "web-1",
                "text": "hello",
                "actor": {"kind": "caller", "id": "spoof", "label": "Spoof"},
                "relayed": True,
                "token": "bad-token",
            })
            conn.request(
                "POST",
                "/api/request",
                body=body,
                headers={
                    "Content-Type": "application/json",
                    "Cookie": cookie,
                },
            )
            resp = conn.getresponse()
            assert resp.status == 200
            resp.read()
            assert "actor" not in captured_requests[-1]
            assert "relayed" not in captured_requests[-1]
            assert "token" not in captured_requests[-1]
            assert captured_requests[-1]["source"] == "web"

            # Second request: server returns code='requires_user' -> HTTP 403!
            body_403 = json.dumps({
                "message": "credentials/answer",
                "session": sid,
                "ask": ask["id"],
                "values": {},
            })
            conn.request(
                "POST",
                "/api/request",
                body=body_403,
                headers={
                    "Content-Type": "application/json",
                    "Cookie": cookie,
                },
            )
            resp_403 = conn.getresponse()
            data_403 = json.loads(resp_403.read().decode())
            assert resp_403.status == 403
            assert data_403["ok"] is False
            assert data_403["code"] == messages.REQUIRES_USER
            conn.close()
        finally:
            door_server.shutdown()
            door_server.server_close()
            thread.join(5)
    finally:
        runtime.stop()
        runtime.store.close()


def test_live_and_replay_multi_actor_speaker_tags_and_pure_human_unchanged(
    make_runtime, paths, tmp_path,
):
    """Pure human sessions remain untagged; multi-actor sessions tag [User],
    [Caller], and [Agent: ...] on BOTH live model calls and replay(), and
    suppress MID_TURN for non-user actors."""
    ws = tmp_path / "peer_actors"
    ws.mkdir()

    # 1. Pure human session: zero [User] tags live or on replay.
    human_model = ScriptedModel([{"content": "Hi human."}])
    rt_human = make_runtime({"Pure human": human_model})
    try:
        sid = send(rt_human, "Pure human", source="cli", workspace=str(ws))["session"]
        run_until_idle(rt_human)
        live_msg = unsent(human_model.calls[0][-1])["content"]
        assert live_msg == "Pure human"
        replayed = replay.replay(Log(paths.sessions / f"{sid}.jsonl").records())
        user_entries = [e for e in replayed if entries.has(e, "user_message")]
        assert "[User]" not in replay.sent(user_entries[0])
    finally:
        rt_human.stop()
        rt_human.store.close()

    # 2. Multi-actor session: O.N.E. starts, human jumps in, Agent follows.
    multi_model = ScriptedModel([
        {"content": "Ack O.N.E."},
        {"content": "Ack human."},
        {"content": "Ack agent."},
    ])
    rt_multi = make_runtime({"From ONE": multi_model})
    server = Server(rt_multi, paths)
    try:
        one_actor = {"kind": "caller", "id": "one", "label": "O.N.E."}
        peer_actor = {"kind": "agent", "id": "rel", "label": "Release"}

        r1 = server.answer({
            "message": "session/submit",
            "id": "m1",
            "text": "From ONE",
            "source": "mcp",
            "actor": one_actor,
            "workspace": str(ws),
        })
        assert r1["ok"] is True
        sid = r1["session"]
        run_until_idle(rt_multi)
        assert unsent(multi_model.calls[0][-1])["content"] == "[Caller: O.N.E.]\nFrom ONE"

        r2 = server.answer({
            "message": "session/submit",
            "id": "m2",
            "session": sid,
            "text": "Switch to port 8090",
            "source": "cli",
        })
        assert r2["ok"] is True
        run_until_idle(rt_multi)
        assert unsent(multi_model.calls[1][-1])["content"] == "[User]\nSwitch to port 8090"

        r3 = server.answer({
            "message": "session/submit",
            "id": "m3",
            "session": sid,
            "text": "Run gate",
            "source": "mcp",
            "actor": peer_actor,
        })
        assert r3["ok"] is True
        run_until_idle(rt_multi)
        assert unsent(multi_model.calls[2][-1])["content"] == "[Agent: Release]\nRun gate"

        # Replay matches the exact same factual speaker tags.
        records = Log(paths.sessions / f"{sid}.jsonl").records()
        replayed = replay.replay(records)
        rendered = [
            replay.sent(e).split("\n\n[Sent ")[0]
            for e in replayed
            if entries.has(e, "user_message")
        ]
        assert rendered == [
            "[Caller: O.N.E.]\nFrom ONE",
            "[User]\nSwitch to port 8090",
            "[Agent: Release]\nRun gate",
        ]

        # Non-user mid-turn steer suppresses MID_TURN; human mid-turn steer keeps MID_TURN.
        from sessions.entries import user_text

        caller_steer = entries.root(
            "user_message", "user",
            text="caller steer",
            source="mcp",
            actor=one_actor,
            mid_turn=True,
        )
        human_steer = entries.root(
            "user_message", "user",
            text="human steer",
            source="cli",
            actor=attribution.DEFAULT_USER_ACTOR.to_dict(),
            mid_turn=True,
        )
        assert replay.MID_TURN not in user_text(caller_steer)
        assert user_text(caller_steer).startswith("[Caller: O.N.E.]\ncaller steer")
        assert user_text(human_steer).startswith(f"{replay.MID_TURN}\nhuman steer")
    finally:
        rt_multi.stop()
        rt_multi.store.close()


def test_atomic_expected_seq_queued_before_log_idempotent_retry_and_preclaim_duplicates(
    make_runtime, paths, tmp_path, monkeypatch,
):
    """expected_seq checks queued-before-log atomically, preserves idempotent retry of
    already-admitted ids, and runs before MessageReplies claim (zero DB rows / zero CUT_OFF
    race on concurrent stale duplicates)."""
    ws = tmp_path / "ws_seq"
    ws.mkdir()
    runtime = make_runtime({
        "First": ScriptedModel([{"content": "Answer 1."}, {"content": "Answer 2."}]),
    })
    server = Server(runtime, paths)
    release = threading.Event()
    try:
        sid = send(runtime, "First", msg_id="t1", workspace=str(ws))["session"]
        run_until_idle(runtime)
        log_path = paths.sessions / f"{sid}.jsonl"
        seq_after_t1 = Log(log_path).records()[-1].seq
        assert seq_after_t1 > 0

        # 1. Stale expected_seq on session/submit aborts with status='seq_advanced' and 0 mutations.
        log_before = log_path.read_bytes()
        inbox_before = runtime.store.rows(sid)
        stale = server.reply_to("session/submit", {
            "message": "session/submit",
            "id": "stale-sub",
            "session": sid,
            "source": "mcp",
            "text": "Should not admit",
            "expected_seq": 1,
        }, version.PROTOCOL)
        assert stale["ok"] is True
        assert stale["status"] == "seq_advanced"
        assert stale["current_seq"] == seq_after_t1
        assert len(stale["events"]) > 0
        assert log_path.read_bytes() == log_before
        assert runtime.store.rows(sid) == inbox_before

        # Admission starts a real runner immediately. Hold it before dequeue so the
        # competing submit observes the queued row with the original log sequence.
        queued = threading.Event()
        run_queued = runtime.run_queued

        def after_second_submit(*args):
            queued.set()
            if not release.wait(10):
                raise TimeoutError("The competing submit did not finish.")
            return run_queued(*args)

        monkeypatch.setattr(runtime, "run_queued", after_second_submit)

        # 2. Matching expected_seq admits cleanly, and a second unlogged request with the same
        # expected_seq BEFORE the turn runs hits queued-before-log closure (seq_advanced, 0 mutations).
        admitted = server.reply_to("session/submit", {
            "message": "session/submit",
            "id": "t2",
            "session": sid,
            "source": "cli",
            "text": "Queued first",
            "expected_seq": seq_after_t1,
        }, version.PROTOCOL)
        assert admitted["ok"] is True and admitted["admitted"] is True

        assert queued.wait(5)
        assert runtime.store.has_queued(sid)
        assert log_path.read_bytes() == log_before
        inbox_after_t2 = runtime.store.rows(sid)
        raced = server.reply_to("session/submit", {
            "message": "session/submit",
            "id": "t2-race",
            "session": sid,
            "source": "mcp",
            "text": "Should see queued input",
            "expected_seq": seq_after_t1,
        }, version.PROTOCOL)
        assert raced["ok"] is True
        assert raced["status"] == "seq_advanced"
        assert raced["current_seq"] == seq_after_t1
        assert runtime.store.rows(sid) == inbox_after_t2
        assert log_path.read_bytes() == log_before
        release.set()

        # 3. Idempotent retry of already-admitted id 't2' STILL returns its prior ack after seq advances.
        run_until_idle(runtime)
        seq_after_t2 = Log(log_path).records()[-1].seq
        assert seq_after_t2 > seq_after_t1
        retry = server.reply_to("session/submit", {
            "message": "session/submit",
            "id": "t2",
            "session": sid,
            "source": "cli",
            "text": "Queued first",
            "expected_seq": seq_after_t1,
        }, version.PROTOCOL)
        assert retry["ok"] is True
        assert retry["admitted"] is False
        assert retry["session"] == sid

        # 4. MessageReplies-backed session/set: concurrent stale duplicates with the SAME id
        # BOTH receive status='seq_advanced' with 0 message_replies rows and 0 mode mutation.
        mode_before = runtime.store.session(sid)["mode"]

        def call_stale_set(_):
            return server.reply_to("session/set", {
                "message": "session/set",
                "id": "dup-set-stale",
                "session": sid,
                "mode": "readOnly",
                "expected_seq": 1,
            }, version.PROTOCOL)

        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(call_stale_set, range(4)))
        assert all(r["ok"] is True and r["status"] == "seq_advanced" for r in results)
        assert runtime.store.message_reply("dup-set-stale") is None
        assert runtime.store.session(sid)["mode"] == mode_before
    finally:
        release.set()
        runtime.stop()
        runtime.store.close()


def test_summary_revision_aba_watch_list_delivery_inside_gather_window(
    make_runtime, paths, tmp_path,
):
    """An ABA cycle (Alpha -> Beta -> Alpha) inside the 100 ms watch_list gather window
    must still emit an upsert with strictly higher summary_revision."""
    ws = tmp_path / "ws_aba"
    ws.mkdir()
    runtime = make_runtime({"Alpha": ScriptedModel([{"content": "ok"}])})
    server = Server(runtime, paths)
    thread = threading.Thread(target=server.serve, daemon=True)
    thread.start()
    assert _wait_for(lambda: paths.socket.exists(), timeout=5.0)
    stream = Connection(paths).watch_list(archived=False)
    events = []
    got_event = threading.Event()

    def reader():
        for ev in stream:
            events.append(ev)
            got_event.set()

    reader_thread = threading.Thread(target=reader, daemon=True)
    reader_thread.start()
    try:
        assert got_event.wait(5)
        conn = Connection(paths)
        sid = conn.call({
            "message": "session/start",
            "title": "Alpha",
            "source": "cli",
            "workspace": str(ws),
        })["session"]
        assert _wait_for(
            lambda: any(
                r["id"] == sid and r["title"] == "Alpha"
                for ev in events
                for r in ev.get("upsert", ())
            ),
            timeout=5.0,
        )
        rev_before = max(
            r["summary_revision"]
            for ev in events
            for r in ev.get("upsert", ())
            if r["id"] == sid
        )
        seen_count = len(events)

        # Perform rapid ABA rename: Alpha -> Beta -> Alpha well inside the 100 ms gather window.
        assert conn.call({
            "message": "session/rename", "id": "aba-1", "session": sid, "title": "Beta",
        })["ok"]
        assert conn.call({
            "message": "session/rename", "id": "aba-2", "session": sid, "title": "Alpha",
        })["ok"]

        # Watcher MUST NOT drop the ABA cycle: it receives an upsert with strictly higher summary_revision.
        assert _wait_for(
            lambda: any(
                r["id"] == sid and r["title"] == "Alpha" and r["summary_revision"] > rev_before
                for ev in events[seen_count:]
                for r in ev.get("upsert", ())
            ),
            timeout=5.0,
        ), events[seen_count:]
    finally:
        stream.close()
        server.stop()
        thread.join(5)
        reader_thread.join(5)
        runtime.stop()
        runtime.store.close()


def test_session_stop_expected_seq_checked_atomically_inside_stop_tree(
    make_runtime, paths, tmp_path, monkeypatch,
):
    """A concurrent admission arriving after stop_turn enters _stop_tree (before
    state.lock is acquired) must be caught inside _stop_tree with 0 mutations."""
    ws = tmp_path / "ws_stop_seq"
    ws.mkdir()
    runtime = make_runtime({
        "First": ScriptedModel([{"content": "Answer 1."}]),
    })
    try:
        sid = send(runtime, "First", msg_id="t1", workspace=str(ws))["session"]
        run_until_idle(runtime)
        seq_after_t1 = Log(paths.sessions / f"{sid}.jsonl").records()[-1].seq

        # Inject a concurrent queued message right after descendant_sessions() runs
        # inside _stop_tree, before _stop_tree acquires state.lock.
        orig_descendants = runtime.descendant_sessions
        injected = []

        def race_on_descendants(target_sid):
            res = orig_descendants(target_sid)
            if target_sid == sid and not injected:
                injected.append(1)
                send(runtime, "Concurrent follow-up", session=sid, msg_id="raced-msg")
            return res

        monkeypatch.setattr(runtime, "descendant_sessions", race_on_descendants)
        reply = runtime.stop_turn(
            sid, "stop-raced", "cli", expected_seq=seq_after_t1,
        )
        assert reply["status"] == "seq_advanced"
        assert reply["current_seq"] == seq_after_t1
        # Zero stop rows admitted and the concurrently queued message stayed queued.
        rows = runtime.store.rows(sid)
        assert not any(r["id"] == "stop-raced" for r in rows)
        raced_row = next(r for r in rows if r["id"] == "raced-msg")
        assert raced_row["status"] == "queued"
    finally:
        runtime.stop()
        runtime.store.close()


def test_stop_operation_receipts_duplicate_in_flight_root_idle_and_targeted_settlement(
    make_runtime, paths, tmp_path, monkeypatch,
):
    """Finding #9: (a) duplicate in-flight stop waits and mirrors settled=False,
    (b) root-idle stop with active descendant records msg_id so replay never stops new work,
    (c) targeted running turn stop waits for runner settlement and reports settled=False on timeout."""
    from components.subagents.service import SubagentsService
    from server.admission import Message

    ws = tmp_path / "ws_stop_receipts"
    ws.mkdir()

    # Part (a): duplicate stop msg_id waits for in-flight stop and mirrors settled=False.
    entered = threading.Event()
    in_turn_ended = threading.Event()
    release = threading.Event()

    class BlockingModel(ScriptedModel):
        def create(self, *args, **kwargs):
            entered.set()
            release.wait(10.0)
            return super().create(*args, **kwargs)

    runtime_a = make_runtime({"Slow": BlockingModel([{"content": "done"}])})
    orig_turn_ended_a = runtime_a.turn_ended

    def slow_turn_ended_a(target_sid, outcome, **kwargs):
        in_turn_ended.set()
        release.wait(10.0)
        return orig_turn_ended_a(target_sid, outcome, **kwargs)

    monkeypatch.setattr(runtime_a, "turn_ended", slow_turn_ended_a)
    runtime_a.start()
    try:
        sid = send(runtime_a, "Slow", workspace=str(ws))["session"]
        assert entered.wait(5.0)

        results = {}

        def do_first():
            results["first"] = runtime_a.stop_turn(
                sid, "dup-stop-1", "cli", settle_timeout_seconds=0.15,
            )

        def do_second():
            assert _wait_for(
                lambda: "dup-stop-1" in runtime_a.admission._in_flight_stops,
                timeout=3.0,
            )
            results["second"] = runtime_a.stop_turn(
                sid, "dup-stop-1", "cli", settle_timeout_seconds=5.0,
            )

        t1 = threading.Thread(target=do_first)
        t2 = threading.Thread(target=do_second)
        t1.start()
        t2.start()
        t1.join(5.0)
        t2.join(5.0)
        assert results["first"]["stopped"] is True
        assert results["first"]["settled"] is False
        # In-flight duplicate waited for first and mirrored settled=False!
        assert results["second"] == results["first"]
        # Subsequent durable replay also faithfully returns settled=False!
        replay_after = runtime_a.stop_turn(sid, "dup-stop-1", "cli")
        assert replay_after == results["first"]
    finally:
        release.set()
        runtime_a.wait(timeout=5.0)
        _wait_for(lambda: runtime_a.state(sid).runner is None, timeout=5.0)
        runtime_a.stop()
        runtime_a.store.close()

    # Part (b): root idle + active descendant -> stop records msg_id -> retry never stops new work.
    child_entered = threading.Event()
    child_release = threading.Event()
    new_root_entered = threading.Event()
    new_root_release = threading.Event()

    root_model = ScriptedModel([
        {"tools": [("start_subagent", {
            "title": "Child",
            "task": "Work in background",
            "context": "fresh",
        })]},
        {"content": "Root idle now."},
        {"content": "New work finished."},
    ])
    orig_root_create = root_model.create

    def root_create(*args, **kwargs):
        if len(root_model.calls) == 2:
            new_root_entered.set()
            assert new_root_release.wait(5.0)
        return orig_root_create(*args, **kwargs)

    root_model.create = root_create

    child_model = ScriptedModel([
        bash("echo child_up > child_up; sleep 30"),
        {"content": "child done"},
    ])
    orig_child_create = child_model.create

    def child_create(*args, **kwargs):
        child_entered.set()
        return orig_child_create(*args, **kwargs)

    child_model.create = child_create

    def subagent_session(sid_arg, info, log=None, ask=PARK):
        client = child_model if info["title"] == "Child" else root_model
        return assembly.server_session(
            paths, sid_arg, info, log=log, ask=ask, client=client,
            instructions=None, workspace=ws, workspace_writes=True,
            limits={"model_retry_seconds": 0, "max_subagent_depth": 2},
        )

    runtime_b = build_runtime(
        paths, subagent_session, model="scripted", services=(SubagentsService(),),
    )
    runtime_b.start()
    try:
        root = send(runtime_b, "Root", mode="full", workspace=str(ws))["session"]
        assert child_entered.wait(10.0)
        assert _wait_for(lambda: (ws / "child_up").exists(), timeout=10.0)
        assert _wait_for(lambda: runtime_b.state(root).runner is None, timeout=10.0)
        child = runtime_b.services["subagents"].below(root)[0]["session"]

        first_stop = runtime_b.stop_turn(
            root, "stop-idle-root", "cli", settle_timeout_seconds=10.0,
        )
        assert first_stop["stopped"] is True
        assert first_stop["settled"] is True
        assert child in first_stop["stopped_descendants"]
        assert any(r["id"] == "stop-idle-root" for r in runtime_b.store.rows(root))

        # Start new work on root, then retry the exact same stop msg_id.
        send(runtime_b, "new work", session=root, msg_id="new-root-turn")
        assert new_root_entered.wait(5.0)
        replayed = runtime_b.stop_turn(root, "stop-idle-root", "cli")
        assert replayed == first_stop
        # The new running turn on root MUST NOT be signalled to stop!
        assert not runtime_b.state(root).running[0].stop.is_set()
        new_root_release.set()
        assert runtime_b.wait(timeout=10.0)
        assert runtime_b.read_records(root)[-1].entry.get("answer") == "New work finished."
    finally:
        child_release.set()
        new_root_release.set()
        runtime_b.wait(timeout=5.0)
        runtime_b.stop()
        runtime_b.store.close()

    # Part (c): targeted running turn stop waits for settlement and reports settled=False on timeout.
    from paths import Paths

    paths_c = Paths(tmp_path / "home_c")
    t_entered = threading.Event()
    t_release = threading.Event()

    class BlockingTargetedModel(ScriptedModel):
        def create(self, *args, **kwargs):
            t_entered.set()
            t_release.wait(10.0)
            return super().create(*args, **kwargs)

    targeted_model = BlockingTargetedModel([{"content": "done"}])

    def targeted_session(sid_arg, info, log=None, ask=PARK):
        return assembly.server_session(
            paths_c, sid_arg, {**info, "confinement": None}, log=log, ask=ask,
            client=targeted_model, instructions=None, workspace=ws,
            workspace_writes=True, limits={"model_retry_seconds": 0},
        )

    runtime_c = build_runtime(paths_c, targeted_session, model="scripted")
    orig_turn_ended_c = runtime_c.turn_ended

    def slow_turn_ended_c(target_sid, outcome, **kwargs):
        t_release.wait(10.0)
        return orig_turn_ended_c(target_sid, outcome, **kwargs)

    monkeypatch.setattr(runtime_c, "turn_ended", slow_turn_ended_c)
    runtime_c.start()
    try:
        sid_c = runtime_c.start_session({
            "title": "Confined", "source": "cli", "mode": "readOnly",
            "network": "off", "model": "scripted", "workspace": str(ws),
        })
        runtime_c.store.update_session(sid_c, confinement="read-only")
        runtime_c.admit(Message(
            id="confined-turn-1", text="work", session=sid_c, source="cli",
        ))
        assert t_entered.wait(5.0)
        targeted_res = runtime_c.stop_turn(
            sid_c, "stop-targeted-1", "cli",
            turn="confined-turn-1", settle_timeout_seconds=0.15,
        )
        assert targeted_res["stopped"] is True
        assert targeted_res["settled"] is False
        # Replaying the targeted stop returns the persisted settled=False receipt.
        assert runtime_c.stop_turn(
            sid_c, "stop-targeted-1", "cli", turn="confined-turn-1",
        ) == targeted_res
    finally:
        t_release.set()
        runtime_c.wait(timeout=5.0)
        _wait_for(lambda: runtime_c.state(sid_c).runner is None, timeout=5.0)
        runtime_c.stop()
        runtime_c.store.close()


def test_missing_source_never_grants_human_authority_direct_and_socket(
    paths, tmp_path, monkeypatch,
):
    """Finding #11: omitting `source` (bare OR with explicit actor.kind='user')
    must never grant human authority on credentials/answer over direct reply_to
    or over the real Unix socket."""
    from client.connection import request as socket_request
    from components.credentials import store as cred_store
    from components.model import servers as model_servers
    from dev.tests.credentials import test_credentials as cred_tests

    ws = tmp_path / "ws_missing_source"
    ws.mkdir()
    cred_tests.configure()
    monkeypatch.delenv("PRIMARY_FIXTURE_KEY", raising=False)
    model = cred_tests.parked_model(cred_tests.form())

    def session(sid, info, log=None, ask=PARK):
        return assembly.server_session(
            paths, sid, info, log=log, ask=ask, client=model,
            instructions=None, workspace=ws, workspace_writes=True,
            limits={"model_retry_seconds": 0},
        )

    runtime = build_runtime(paths, session, model="scripted")
    server = Server(runtime, paths)
    ready = threading.Event()
    thread = threading.Thread(target=server.serve, kwargs={"ready": ready}, daemon=True)
    thread.start()
    try:
        assert ready.wait(10.0)
        sid = send(runtime, "setup", mode="readOnly", workspace=str(ws))["session"]
        assert _wait_for(lambda: runtime.store.open_ask(sid) is not None, timeout=10.0)
        ask = runtime.store.open_ask(sid)
        assert ask["kind"] == "secret"

        bare_req = {
            "message": "credentials/answer",
            "protocol": version.PROTOCOL,
            "id": "no-source-bare",
            "session": sid,
            "ask": ask["id"],
            "values": {"api_key": cred_tests.SECRET},
        }
        forged_req = {
            **bare_req,
            "id": "no-source-forged",
            "actor": {"kind": "user", "id": "user", "label": "User"},
        }

        # 1. Direct reply_to checks.
        direct_bare = server.reply_to("credentials/answer", bare_req, version.PROTOCOL)
        assert direct_bare["ok"] is False
        assert direct_bare["code"] == messages.REQUIRES_USER
        direct_forged = server.reply_to("credentials/answer", forged_req, version.PROTOCOL)
        assert direct_forged["ok"] is False
        assert direct_forged["code"] == messages.AUTHORIZATION_REFUSED

        # 2. Real Unix socket checks.
        token = server.app_token.current()
        sock_bare = socket_request(paths.socket, {**bare_req, "token": token})
        assert sock_bare["ok"] is False
        assert sock_bare["code"] == messages.REQUIRES_USER
        sock_forged = socket_request(paths.socket, {**forged_req, "token": token})
        assert sock_forged["ok"] is False
        assert sock_forged["code"] == messages.AUTHORIZATION_REFUSED

        # Secret was not saved and ask is still open.
        assert runtime.services["credentials"].store.get_secret(cred_tests.REF) is None
        assert runtime.store.open_ask(sid)["id"] == ask["id"]

        # 3. Legitimate human source="cli" succeeds over the socket.
        ok_reply = socket_request(
            paths.socket,
            {**bare_req, "id": "human-cli-ok", "source": "cli", "token": token},
        )
        assert ok_reply == {"ok": True, "saved": True}
        assert runtime.wait(timeout=10.0)
        assert _wait_for(lambda: runtime.state(sid).runner is None, timeout=5.0)
        assert model_servers.api_key(model_servers.find(cred_tests.TARGET)) == cred_tests.SECRET
    finally:
        server.stop()
        thread.join(10.0)


def test_expected_seq_single_ordering_point_across_all_three_boundaries(
    paths, tmp_path, monkeypatch,
):
    """Finding #12: verify atomic expected_seq ordering across:
    (a) queued-to-logged transition (open_turn + store.begin under state.lock),
    (b) MessageReplies deferred claim (zero running/cut_off rows on seq_advanced),
    (c) ProjectsService.set_session_project lock-release before append_side_record."""
    from components.projects import entries as projects_entries, service as projects_service, store as projects_store

    ws = tmp_path / "ws_seq_boundaries"
    ws.mkdir()
    proj_dir = tmp_path / "proj_alpha"
    proj_dir.mkdir()
    models = {
        "S": ScriptedModel([
            {"content": "Answer 1."},
            {"content": "Answer 2."},
            {"content": "Answer 3."},
        ]),
    }

    def session(sid, info, log=None, ask=PARK):
        return assembly.server_session(
            paths, sid, info, log=log, ask=ask, client=models["S"],
            instructions=None, workspace=ws, workspace_writes=True,
            limits={"model_retry_seconds": 0},
        )

    runtime = build_runtime(
        paths, session, model="scripted",
        services=(projects_service.ProjectsService(),),
    )
    server = Server(runtime, paths)
    runtime.start()
    try:
        sid = send(runtime, "Turn 1", title="S", workspace=str(ws))["session"]
        assert runtime.wait(timeout=10.0)
        seq1 = Log(paths.sessions / f"{sid}.jsonl").records()[-1].seq

        # Boundary (a): pause inside store.begin during Turn 2's open_turn -> begin.
        # open_turn appends (and fsyncs) outside state.lock, then store.begin marks the
        # inbox row delivered under state.lock; check_expected_seq reads the queued inbox
        # before the log cursor under state.lock, so concurrent session/set(expected_seq=seq1)
        # waits for state.lock and observes seq > seq1!
        in_begin = threading.Event()
        release_begin = threading.Event()
        orig_begin = runtime.store.begin

        def slow_begin(arrival, target_sid):
            if target_sid == sid and not in_begin.is_set():
                in_begin.set()
                assert release_begin.wait(5.0)
            return orig_begin(arrival, target_sid)

        monkeypatch.setattr(runtime.store, "begin", slow_begin)
        send(runtime, "Turn 2", session=sid, msg_id="turn-2-msg")
        assert in_begin.wait(5.0)

        set_box = {}

        def concurrent_set():
            set_box["reply"] = server.reply_to(
                "session/set",
                {
                    "message": "session/set",
                    "id": "set-boundary-a",
                    "session": sid,
                    "mode": "full",
                    "source": "cli",
                    "expected_seq": seq1,
                },
                version.PROTOCOL,
            )

        t_set = threading.Thread(target=concurrent_set)
        t_set.start()
        # Give t_set a moment to block on state.lock while slow_begin holds it.
        time.sleep(0.05)
        assert "reply" not in set_box
        release_begin.set()
        t_set.join(5.0)
        assert runtime.wait(timeout=10.0)
        assert set_box["reply"]["ok"] is True
        assert set_box["reply"]["status"] == "seq_advanced"
        assert set_box["reply"]["current_seq"] > seq1
        # Boundary (b) verified simultaneously: ZERO message_replies row ever written!
        assert runtime.store.message_reply("set-boundary-a") is None
        assert runtime.store.session(sid)["mode"] != "full"

        # Boundary (b) direct race: advance log right before set_session acquires state.lock.
        seq2 = Log(paths.sessions / f"{sid}.jsonl").records()[-1].seq
        orig_set_session = runtime.set_session
        raced_b = []

        def raced_set_session(*args, **kwargs):
            if not raced_b:
                raced_b.append(1)
                runtime.append_side_record(
                    sid, entries.root("note", "system", text="concurrent advance b"),
                )
            return orig_set_session(*args, **kwargs)

        monkeypatch.setattr(runtime, "set_session", raced_set_session)
        reply_b = server.reply_to(
            "session/set",
            {
                "message": "session/set",
                "id": "set-boundary-b",
                "session": sid,
                "mode": "full",
                "source": "cli",
                "expected_seq": seq2,
            },
            version.PROTOCOL,
        )
        assert reply_b["ok"] is True
        assert reply_b["status"] == "seq_advanced"
        assert reply_b["current_seq"] == seq2 + 1
        assert runtime.store.message_reply("set-boundary-b") is None
        assert runtime.store.session(sid)["mode"] != "full"

        # Boundary (c): ProjectsService.set_session_project releases state.lock before
        # calling append_side_record -> concurrent log advance must be caught inside
        # append_side_record under state.lock with zero claim row & zero project log record!
        project = projects_store.add_project(paths.projects, str(proj_dir), name="Alpha")
        seq3 = Log(paths.sessions / f"{sid}.jsonl").records()[-1].seq
        orig_append_side = runtime.append_side_record
        raced_c = []

        def raced_append_side(target_sid, entry, **kwargs):
            if target_sid == sid and not raced_c:
                raced_c.append(1)
                orig_append_side(
                    sid, entries.root("note", "system", text="concurrent advance c"),
                )
            return orig_append_side(target_sid, entry, **kwargs)

        monkeypatch.setattr(runtime, "append_side_record", raced_append_side)
        reply_c = server.reply_to(
            "session/project_set",
            {
                "message": "session/project_set",
                "id": "proj-boundary-c",
                "session": sid,
                "project_id": project.project_id,
                "source": "cli",
                "expected_seq": seq3,
            },
            version.PROTOCOL,
        )
        assert reply_c["ok"] is True
        assert reply_c["status"] == "seq_advanced"
        assert reply_c["current_seq"] == seq3 + 1
        assert runtime.store.message_reply("proj-boundary-c") is None
        assert runtime.services["projects"].project_id_for(sid) is None
        log_entries = [r.entry.type for r in Log(paths.sessions / f"{sid}.jsonl").records()]
        assert "projects/session_project_set" not in log_entries
    finally:
        release_begin.set()
        runtime.stop()
        runtime.store.close()


def test_authenticated_actor_flows_through_stop_set_and_continue(
    make_runtime, paths, tmp_path,
):
    """Finding #13: named caller O.N.E. preserves its Actor through session/stop,
    session/set, and session/continue (inbox, log entries, switch note, and replay)."""

    ws = tmp_path / "workspace"
    ws.mkdir(exist_ok=True)
    one_actor = {"kind": "caller", "id": "one", "label": "O.N.E."}
    model = ScriptedModel([
        bash("echo started_actor > started_actor; sleep 30"),
        {"content": "Continued cleanly."},
    ])
    runtime = make_runtime({"Human": model})
    server = Server(runtime, paths)
    runtime.start()
    try:
        # 1. Human starts turn 1; O.N.E. stops it via session/stop.
        start_reply = server.reply_to(
            "session/submit",
            {
                "message": "session/submit",
                "id": "human-turn-1",
                "text": "Start working",
                "title": "Human",
                "mode": "full",
                "source": "cli",
                "workspace": str(ws),
            },
            version.PROTOCOL,
        )
        assert start_reply["ok"] is True
        sid = start_reply["session"]
        assert _wait_for(lambda: (ws / "started_actor").exists(), timeout=10.0)

        stop_reply = server.reply_to(
            "session/stop",
            {
                "message": "session/stop",
                "id": "one-stop-1",
                "session": sid,
                "source": "one",
                "actor": one_actor,
            },
            version.PROTOCOL,
        )
        assert stop_reply["ok"] is True
        assert stop_reply["stopped"] is True
        assert stop_reply["settled"] is True
        assert runtime.wait(timeout=5.0)

        stop_row = next(r for r in runtime.store.rows(sid) if r["id"] == "one-stop-1")
        assert json.loads(stop_row["payload"])["actor"] == one_actor
        turn1_end = runtime.read_records(sid)[-1].entry
        assert entries.has(turn1_end, "turn_end")
        assert turn1_end.get("actor") == one_actor
        assert turn1_end.get("detail") == "stop from O.N.E."

        # 2. O.N.E. changes mode via session/set; then continues via session/continue.
        set_reply = server.reply_to(
            "session/set",
            {
                "message": "session/set",
                "id": "one-set-1",
                "session": sid,
                "mode": "workspace",
                "source": "one",
                "actor": one_actor,
            },
            version.PROTOCOL,
        )
        assert set_reply["ok"] is True
        assert set_reply["set"] == {"mode": "workspace"}

        cont_reply = server.reply_to(
            "session/continue",
            {
                "message": "session/continue",
                "id": "one-cont-1",
                "session": sid,
                "source": "one",
                "actor": one_actor,
            },
            version.PROTOCOL,
        )
        assert cont_reply["ok"] is True
        assert cont_reply["admitted"] is True
        assert runtime.wait(timeout=10.0)

        cont_row = next(r for r in runtime.store.rows(sid) if r["id"] == "one-cont-1")
        assert json.loads(cont_row["payload"])["actor"] == one_actor

        # Verify durable log entries and session/read projection (P13 vs P12).
        all_records = runtime.read_records(sid)
        switch_rec = next(r for r in all_records if entries.has(r.entry, "switch"))
        assert switch_rec.entry.get("actor") == one_actor
        assert "O.N.E. changed these session settings." in (switch_rec.entry.get("text") or "")
        assert "the user changed" not in (switch_rec.entry.get("text") or "")

        cont_rec = next(r for r in all_records if r.entry.get("continue"))
        assert cont_rec.entry.get("actor") == one_actor
        assert cont_rec.entry.get("text") == (
            "[O.N.E. asked you to continue from where the last turn stopped.]"
        )
        assert "The user asked you" not in cont_rec.entry.get("text")

        # Multi-actor replay must render factual speaker tags for both User and O.N.E.
        replayed = replay.replay(all_records)
        projected_texts = [entries.project(item) for item in replayed]
        assert any("[User]\nStart working" in (t or "") for t in projected_texts)
        assert any(
            "[Caller: O.N.E.]\n[O.N.E. asked you to continue from where the last turn stopped.]"
            in (t or "")
            for t in projected_texts
        )

        # Current records identify their actor.
        read_p13 = server.reply_to(
            "session/read", {"message": "session/read", "session": sid}, version.PROTOCOL,
        )
        assert any(
            r["entry"].get("fields", {}).get("actor") == one_actor
            for r in read_p13["records"]
        )
        assert not server.reply_to("session/read", {"session": sid}, 12)["ok"]
    finally:
        runtime.stop()
        runtime.store.close()


def v2_request_hash(request, *, relayed):
    import hashlib

    asked = {k: v for k, v in request.items() if k not in ("id", "protocol", "token")}
    body = {"principal": "relayed" if relayed else "local", "request": asked}
    return "v2:" + hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()[:32]


def test_current_receipts_replay_and_obsolete_digests_block_execution(make_runtime, paths, tmp_path):
    from server.idempotency import MessageReplies, request_hash

    ws = tmp_path / "ws_idemp_v3"
    ws.mkdir()
    runtime = make_runtime({"Hi": ScriptedModel([{"content": "ok"}])})
    try:
        replies_store = MessageReplies(runtime.store)
        local_user = Principal(relayed=False, actor=attribution.DEFAULT_USER_ACTOR)
        relayed_user = Principal(relayed=True, actor=attribution.DEFAULT_USER_ACTOR)
        mcp_caller = Principal(
            relayed=False, actor=attribution.Actor("caller", "mcp", "MCP"),
        )
        unknown_caller = Principal(
            relayed=False, actor=attribution.UNKNOWN_CALLER_ACTOR,
        )

        # 1. Fresh post-upgrade request stores a v3: digest.
        fresh_req = {"id": "fresh-v3", "session": "s1", "title": "New", "source": "cli"}
        ran = []
        reply = replies_store.run(
            "session/rename", fresh_req,
            lambda r: (ran.append(1), {"ok": True})[1],
            principal=local_user,
        )
        assert reply == {"ok": True}
        row = runtime.store.message_reply("fresh-v3")
        assert row["request_hash"].startswith("v3:")
        assert row["request_hash"] == request_hash(
            {**fresh_req, "message": "session/rename"}, principal=local_user,
        )

        assert replies_store.run(
            "session/rename", fresh_req, lambda r: pytest.fail("must replay"), principal=local_user,
        ) == {"ok": True, "replayed": True}
        assert ran == [1]

        upload_local = {
            "id": "v2-upload-local",
            "filename": "note.txt",
            "source": "cli",
        }
        v2_local = v2_request_hash(
            {**upload_local, "message": "attachment/upload"}, relayed=False,
        )
        assert v2_local.startswith("v2:")
        runtime.store.claim_reply("v2-upload-local", "attachment/upload", v2_local)
        runtime.store.keep_reply(
            "v2-upload-local", json.dumps({"ok": True, "attachment_id": "att-1"}),
        )

        local_replay = replies_store.run(
            "attachment/upload", upload_local,
            lambda r: pytest.fail("must replay instead of re-executing"),
            principal=local_user,
        )
        assert local_replay["ok"] is False

        # Mismatched transport (relayed vs local) -> refused!
        bad_transport = replies_store.run(
            "attachment/upload", upload_local,
            lambda r: pytest.fail("must not re-execute"),
            principal=relayed_user,
        )
        assert bad_transport["ok"] is False
        assert "another request" in bad_transport["error"]

        # 3. Pre-upgrade v2: digest with relayed=True replays cleanly for relayed web user.
        upload_web = {
            "id": "v2-upload-web",
            "filename": "web.txt",
            "source": "web",
        }
        v2_relayed = v2_request_hash(
            {**upload_web, "message": "attachment/upload"}, relayed=True,
        )
        runtime.store.claim_reply("v2-upload-web", "attachment/upload", v2_relayed)
        runtime.store.keep_reply(
            "v2-upload-web", json.dumps({"ok": True, "attachment_id": "att-2"}),
        )
        web_replay = replies_store.run(
            "attachment/upload", upload_web,
            lambda r: pytest.fail("must replay"),
            principal=relayed_user,
        )
        assert web_replay["ok"] is False

        # 4. Ambiguous non-user or omitted-source v2: replay on principal_messages is refused!
        upload_mcp = {"id": "v2-upload-mcp", "filename": "x.txt", "source": "mcp"}
        v2_mcp = v2_request_hash(
            {**upload_mcp, "message": "attachment/upload"}, relayed=False,
        )
        runtime.store.claim_reply("v2-upload-mcp", "attachment/upload", v2_mcp)
        runtime.store.keep_reply(
            "v2-upload-mcp", json.dumps({"ok": True, "attachment_id": "att-3"}),
        )
        mcp_denied = replies_store.run(
            "attachment/upload", upload_mcp,
            lambda r: pytest.fail("must not re-execute"),
            principal=mcp_caller,
        )
        assert mcp_denied["ok"] is False
        assert "another request" in mcp_denied["error"]

        upload_nosrc = {"id": "v2-upload-nosrc", "filename": "y.txt"}
        v2_nosrc = v2_request_hash(
            {**upload_nosrc, "message": "attachment/upload"}, relayed=False,
        )
        runtime.store.claim_reply("v2-upload-nosrc", "attachment/upload", v2_nosrc)
        runtime.store.keep_reply(
            "v2-upload-nosrc", json.dumps({"ok": True, "attachment_id": "att-4"}),
        )
        nosrc_denied = replies_store.run(
            "attachment/upload", upload_nosrc,
            lambda r: pytest.fail("must not re-execute"),
            principal=unknown_caller,
        )
        assert nosrc_denied["ok"] is False
        assert "another request" in nosrc_denied["error"]

        rename_req = {"id": "v2-rename", "session": "s1", "title": "Old"}
        v2_rename = v2_request_hash(
            {**rename_req, "message": "session/rename"}, relayed=False,
        )
        runtime.store.claim_reply("v2-rename", "session/rename", v2_rename)
        runtime.store.keep_reply("v2-rename", json.dumps({"ok": True}))
        assert replies_store.run(
            "session/rename", rename_req,
            lambda r: pytest.fail("must replay"),
            principal=unknown_caller,
        )["ok"] is False
        assert replies_store.run(
            "session/rename",
            {**rename_req, "actor": {"kind": "caller", "id": "one", "label": "O.N.E."}},
            lambda r: pytest.fail("must not re-execute"),
            principal=Principal(actor=attribution.Actor("caller", "one", "O.N.E.")),
        )["ok"] is False
    finally:
        runtime.stop()
        runtime.store.close()


def test_unfinished_stop_receipt_recovers_without_deadlock_and_preserves_withdrawn(
    paths, tmp_path,
):
    """Finding #1: retrying an unfinished stop row (committed without result)
    recovers outside held locks without deadlocking, preserves persisted
    withdrawn messages, reaps surviving descendants, persists result, and
    never blocks unrelated sessions."""
    from components.subagents.service import SubagentsService
    from server.admission import Message, _stop_fingerprint

    ws = tmp_path / "ws_stop_recover"
    ws.mkdir()
    child_entered = threading.Event()

    root_model = ScriptedModel([
        {"tools": [("start_subagent", {
            "title": "Child",
            "task": "Work in background",
            "context": "fresh",
        })]},
        bash("echo root_wait > root_wait; sleep 30"),
        {"content": "Root done."},
    ])
    child_model = ScriptedModel([
        bash("echo child_alive > child_alive; sleep 30"),
        {"content": "Child done."},
    ])
    unrelated_model = ScriptedModel([{"content": "Unrelated ok."}])

    orig_child_create = child_model.create

    def child_create(*args, **kwargs):
        child_entered.set()
        return orig_child_create(*args, **kwargs)

    child_model.create = child_create

    def session(sid_arg, info, log=None, ask=PARK):
        if info["title"] == "Child":
            client = child_model
        elif info["title"] == "Unrelated":
            client = unrelated_model
        else:
            client = root_model
        return assembly.server_session(
            paths, sid_arg, info, log=log, ask=ask, client=client,
            instructions=None, workspace=ws, workspace_writes=True,
            limits={"model_retry_seconds": 0, "max_subagent_depth": 2},
        )

    runtime = build_runtime(
        paths, session, model="scripted", services=(SubagentsService(),),
    )
    runtime.start()
    try:
        root = send(runtime, "Root", mode="full", workspace=str(ws))["session"]
        assert child_entered.wait(10.0)
        assert _wait_for(lambda: (ws / "child_alive").exists(), timeout=10.0)
        assert _wait_for(lambda: (ws / "root_wait").exists(), timeout=10.0)
        child = runtime.services["subagents"].below(root)[0]["session"]

        # Queue a follow-up while root is busy so admit_stop withdraws and persists it.
        follow_ack = runtime.admit(Message(
            id="queued-follow-1", text="follow up text", session=root,
            source="cli", when_busy="queue",
        ))
        assert follow_ack["handled_as"] == "queued"

        # Simulate a crash right after admit_stop commits and before save_stop_result.
        root_row = next(r for r in runtime.store.rows(root) if r["status"] == "delivered")
        actor_dict = attribution.DEFAULT_USER_ACTOR.to_dict()
        fp = _stop_fingerprint(root, None, None, None, "cli")
        withdrawn = runtime.store.admit_stop(
            "crash-stop-1", root, "cli", root_row, actor=actor_dict, fingerprint=fp,
        )
        assert [item["id"] for item in withdrawn] == ["queued-follow-1"]
        stop_row = next(r for r in runtime.store.rows(root) if r["id"] == "crash-stop-1")
        stop_payload = json.loads(stop_row["payload"])
        assert "result" not in stop_payload
        assert [item["id"] for item in stop_payload["withdrawn"]] == ["queued-follow-1"]

        # Retry the exact same stop msg_id -> must complete without deadlocking!
        box = {}

        def run_retry():
            box["result"] = runtime.stop_turn(
                root, "crash-stop-1", "cli", settle_timeout_seconds=10.0,
            )

        t_retry = threading.Thread(target=run_retry)
        t_retry.start()
        t_retry.join(10.0)
        assert not t_retry.is_alive(), "unfinished stop replay deadlocked"
        result = box["result"]
        assert result["stopped"] is True
        assert result["settled"] is True
        assert [item["id"] for item in result["withdrawn"]] == ["queued-follow-1"]
        assert child in result["stopped_descendants"]

        # Persisted result is now stored and replays cleanly.
        saved_row = next(r for r in runtime.store.rows(root) if r["id"] == "crash-stop-1")
        assert json.loads(saved_row["payload"])["result"] == result
        assert runtime.stop_turn(root, "crash-stop-1", "cli") == result

        # An unrelated session can still admit and complete a turn without blocking.
        other = send(runtime, "Unrelated", mode="full", workspace=str(ws))["session"]
        assert runtime.wait(timeout=10.0)
        assert runtime.read_records(other)[-1].entry.get("answer") == "Unrelated ok."
    finally:
        runtime.stop()
        runtime.store.close()


def test_stop_id_bound_to_request_and_principal_and_atomic_queued_withdraw(
    paths, tmp_path, monkeypatch,
):
    """Finding #2: stop IDs reject mismatched turn or principal both in-flight
    and durably, and targeted queued withdrawal + stop receipt commit in one
    SQLite transaction."""
    from paths import models_file
    from server.admission import Message

    models_file().write_text(models_file().read_text().replace("32768", "65536"))
    ws = tmp_path / "ws_stop_fp"
    ws.mkdir()
    a_entered = threading.Event()
    a_release = threading.Event()
    a_done = threading.Event()
    b_entered = threading.Event()
    b_release = threading.Event()

    class TwoTurnModel(ScriptedModel):
        def create(self, *args, **kwargs):
            msgs = kwargs.get("messages") or (args[1] if len(args) > 1 else ())
            all_text = " ".join(str(m.get("content", "")) for m in msgs)
            if "work B" in all_text and not b_entered.is_set():
                b_entered.set()
                b_release.wait(10.0)
                return super().create(*args, **kwargs)
            if "work A" in all_text and not a_entered.is_set():
                a_entered.set()
                a_release.wait(10.0)
                try:
                    return super().create(*args, **kwargs)
                finally:
                    a_done.set()
            return super().create(*args, **kwargs)

    model = TwoTurnModel([
        {"content": "Turn A done.", "prompt_tokens": 100},
        {"content": "Turn B done.", "prompt_tokens": 100},
    ])

    def session(sid_arg, info, log=None, ask=PARK):
        return assembly.server_session(
            paths, sid_arg, {**info, "confinement": None}, log=log, ask=ask,
            client=model, instructions=None, workspace=ws, workspace_writes=True,
            limits={"model_retry_seconds": 0},
        )

    runtime = build_runtime(paths, session, model="scripted")
    orig_turn_ended = runtime.turn_ended

    def slow_turn_ended(target_sid, outcome, **kwargs):
        a_release.wait(10.0)
        return orig_turn_ended(target_sid, outcome, **kwargs)

    monkeypatch.setattr(runtime, "turn_ended", slow_turn_ended)
    runtime.start()
    try:
        sid = runtime.start_session({
            "title": "Confined", "source": "cli", "mode": "readOnly",
            "network": "off", "model": "scripted", "workspace": str(ws),
        })
        runtime.store.update_session(sid, confinement="read-only")

        # Start turn A and wait until it is running.
        runtime.admit(Message(id="turn-a", text="work A", session=sid, source="cli"))
        assert a_entered.wait(5.0)

        cli_principal = Principal(relayed=False, actor=attribution.DEFAULT_USER_ACTOR)
        relayed_principal = Principal(relayed=True, actor=attribution.DEFAULT_USER_ACTOR)
        mcp_principal = Principal(
            relayed=False, actor=attribution.Actor("caller", "mcp", "MCP"),
        )

        # Launch stop for turn A in flight (holds _in_flight_stops["stop-shared"]).
        first_box = {}

        def stop_a():
            first_box["res"] = runtime.stop_turn(
                sid, "stop-shared", "cli", turn="turn-a",
                settle_timeout_seconds=0.25, principal=cli_principal,
            )

        t_stop = threading.Thread(target=stop_a)
        t_stop.start()
        assert _wait_for(
            lambda: "stop-shared" in runtime.admission._in_flight_stops,
            timeout=3.0,
        )

        # In-flight duplicate targeting turn B is refused!
        with pytest.raises(Refused, match="message id already used"):
            runtime.stop_turn(
                sid, "stop-shared", "cli", turn="turn-b", principal=cli_principal,
            )

        # In-flight duplicate from a different transport for the same user is refused!
        with pytest.raises(Refused, match="message id already used"):
            runtime.stop_turn(
                sid, "stop-shared", "web", turn="turn-a", principal=relayed_principal,
            )

        t_stop.join(5.0)
        assert first_box["res"]["stopped"] is True
        a_release.set()
        assert a_done.wait(5.0)
        assert runtime.wait(timeout=10.0)
        assert _wait_for(lambda: runtime.state(sid).runner is None, timeout=5.0)

        # Start turn B; durable duplicate targeting turn B or from different transport is refused!
        runtime.admit(Message(id="turn-b", text="work B", session=sid, source="cli"))
        assert b_entered.wait(5.0)
        with pytest.raises(Refused, match="message id already used"):
            runtime.stop_turn(
                sid, "stop-shared", "cli", turn="turn-b", principal=cli_principal,
            )
        with pytest.raises(Refused, match="message id already used"):
            runtime.stop_turn(
                sid, "stop-shared", "web", turn="turn-a", principal=relayed_principal,
            )
        # Distinct caller (mcp) has its own caller-scoped namespace for "stop-shared":
        # targeting an already-finished turn does not collide with cli's stop-shared,
        # and reusing it for turn-b IS refused for mcp.
        mcp_res = runtime.stop_turn(
            sid, "stop-shared", "mcp", turn="turn-a", principal=mcp_principal,
        )
        assert mcp_res["stopped"] is False
        with pytest.raises(Refused, match="message id already used"):
            runtime.stop_turn(
                sid, "stop-shared", "mcp", turn="turn-b", principal=mcp_principal,
            )
        # Turn B was NOT stopped and completes cleanly!
        assert not runtime.state(sid).running[0].stop.is_set()
        b_release.set()
        assert runtime.wait(timeout=10.0)
        assert runtime.read_records(sid)[-1].entry.get("answer") == "Turn B done."

        # Atomic queued withdrawal + stop receipt: rollback on INSERT failure, commit together on success.
        runtime.started = False
        runtime.admit(Message(id="queued-turn-c", text="queued C", session=sid, source="cli"))
        q_row = next(r for r in runtime.store.rows(sid) if r["id"] == "queued-turn-c")
        assert q_row["status"] == "queued"

        # Install a trigger that aborts INSERT of stop rows to prove single-transaction rollback.
        runtime.store.write(lambda db: db.execute(
            "CREATE TEMP TRIGGER fail_stop_insert BEFORE INSERT ON inbox "
            "WHEN NEW.kind = 'stop' BEGIN SELECT RAISE(ABORT, 'simulated_crash'); END"
        ))
        with pytest.raises(Exception, match="simulated_crash"):
            runtime.store.withdraw_and_record_stop(
                "stop-queued-c", sid, "cli", q_row["arrival"],
                turn="queued-turn-c", actor=attribution.DEFAULT_USER_ACTOR.to_dict(),
                fingerprint="fp-c",
            )
        # Withdrawal rolled back completely; queued turn is still queued and no stop row exists!
        q_after_fail = next(r for r in runtime.store.rows(sid) if r["id"] == "queued-turn-c")
        assert q_after_fail["status"] == "queued"
        assert not any(r["id"] == "stop-queued-c" for r in runtime.store.rows(sid))

        # Remove trigger and call targeted stop -> withdraws AND persists finalized receipt atomically.
        runtime.store.write(lambda db: db.execute("DROP TRIGGER fail_stop_insert"))
        stopped_q = runtime.stop_turn(
            sid, "stop-queued-c", "cli", turn="queued-turn-c", principal=cli_principal,
        )
        assert stopped_q["stopped"] is True
        assert [w["id"] for w in stopped_q["withdrawn"]] == ["queued-turn-c"]
        stop_c_row = next(r for r in runtime.store.rows(sid) if r["id"] == "stop-queued-c")
        stop_c_payload = json.loads(stop_c_row["payload"])
        assert stop_c_payload["result"] == stopped_q
        assert [w["id"] for w in stop_c_payload["withdrawn"]] == ["queued-turn-c"]
    finally:
        a_release.set()
        b_release.set()
        runtime.stop()
        runtime.store.close()


def test_confined_parked_stop_expected_seq_checked_atomically_after_held(
    paths, tmp_path, monkeypatch,
):
    """Finding #3: a follow-up submitted while a confined turn is parked and
    held() has reserved the runner must cause stop_turn(expected_seq=...) to
    return seq_advanced without withdrawing the follow-up or declining the ask."""
    from contextlib import contextmanager
    from server.admission import Message

    ws = tmp_path / "ws_parked_seq"
    ws.mkdir()
    model = ScriptedModel([
        bash("echo hi > out.txt"),
        {"content": "Done."},
    ])

    def session(sid_arg, info, log=None, ask=PARK):
        built = assembly.server_session(
            paths, sid_arg, {**info, "confinement": None}, log=log, ask=ask,
            client=model, instructions=None, workspace=ws, workspace_writes=False,
            limits={"model_retry_seconds": 0},
        )
        return attach_ask_when(built, lambda call: "needs approval")

    runtime = build_runtime(
        paths, session, model="scripted", make_consent=lambda _: FakeConsent(),
    )
    server = Server(runtime, paths)
    try:
        sid = runtime.start_session({
            "title": "ConfinedAsk", "source": "cli", "mode": "workspace",
            "network": "off", "model": "scripted", "workspace": str(ws),
        })
        runtime.store.update_session(sid, confinement="workspace-only")
        runtime.admit(Message(id="confined-ask-turn", text="run bash", session=sid, source="cli"))
        go(runtime)
        ask = runtime.store.open_ask(sid)
        assert ask is not None
        parked_seq = Log(paths.sessions / f"{sid}.jsonl").records()[-1].seq

        # Inject a concurrent session/submit follow-up right after held(sid) reserves runner.
        orig_held = runtime.held
        injected = []

        @contextmanager
        def racing_held(target_sid, *args, **kwargs):
            with orig_held(target_sid, *args, **kwargs) as row:
                if target_sid == sid and not injected:
                    injected.append(1)
                    sub = server.reply_to("session/submit", {
                        "message": "session/submit",
                        "id": "follow-after-held",
                        "session": sid,
                        "source": "cli",
                        "text": "Keep this follow-up",
                    }, version.PROTOCOL)
                    assert sub["ok"] is True
                    assert sub["admitted"] is True
                    assert sub["handled_as"] == "queued"
                yield row

        monkeypatch.setattr(runtime, "held", racing_held)
        stop_reply = server.reply_to("session/stop", {
            "message": "session/stop",
            "id": "stop-stale-parked",
            "session": sid,
            "source": "cli",
            "turn": "confined-ask-turn",
            "decline_ask": ask["id"],
            "expected_seq": parked_seq,
        }, version.PROTOCOL)
        assert injected == [1]
        assert stop_reply["ok"] is True
        assert stop_reply["status"] == "seq_advanced"
        assert stop_reply["current_seq"] == parked_seq
        # Ask remains open, follow-up stays queued (not withdrawn), zero stop row written!
        assert runtime.store.open_ask(sid)["id"] == ask["id"]
        rows = runtime.store.rows(sid)
        assert not any(r["id"] == "stop-stale-parked" for r in rows)
        follow_row = next(r for r in rows if r["id"] == "follow-after-held")
        assert follow_row["status"] == "queued"
    finally:
        runtime.stop()
        runtime.store.close()


def test_multi_actor_pending_settings_preserve_per_field_authorship(
    make_runtime, paths, tmp_path,
):
    """Finding #9: when Human sets mode and O.N.E. sets network before the next
    turn, Turn 2 writes two distinct switch entries attributing each setting
    strictly to its true author in both the durable log and replay."""
    ws = tmp_path / "ws_multi_switch"
    ws.mkdir()
    one_actor = {"kind": "caller", "id": "one", "label": "O.N.E."}
    human_actor = attribution.DEFAULT_USER_ACTOR.to_dict()
    model = ScriptedModel([
        {"content": "Turn 1 done."},
        {"content": "Turn 2 done."},
    ])
    runtime = make_runtime({"Multi": model})
    server = Server(runtime, paths)
    runtime.start()
    try:
        r1 = server.reply_to("session/submit", {
            "message": "session/submit",
            "id": "ms-1",
            "text": "Start",
            "title": "Multi",
            "mode": "full",
            "network": "off",
            "source": "cli",
            "workspace": str(ws),
        }, version.PROTOCOL)
        assert r1["ok"] is True
        sid = r1["session"]
        assert runtime.wait(timeout=10.0)

        # Human changes mode, then O.N.E. changes network before Turn 2.
        set_human = server.reply_to("session/set", {
            "message": "session/set",
            "id": "ms-set-human",
            "session": sid,
            "mode": "workspace",
            "source": "cli",
        }, version.PROTOCOL)
        assert set_human["ok"] is True
        set_one = server.reply_to("session/set", {
            "message": "session/set",
            "id": "ms-set-one",
            "session": sid,
            "network": "on",
            "source": "one",
            "actor": one_actor,
        }, version.PROTOCOL)
        assert set_one["ok"] is True

        r2 = server.reply_to("session/submit", {
            "message": "session/submit",
            "id": "ms-2",
            "session": sid,
            "text": "Second turn",
            "source": "cli",
        }, version.PROTOCOL)
        assert r2["ok"] is True
        assert runtime.wait(timeout=10.0)

        records = runtime.read_records(sid)
        switches = [r for r in records if timeline.is_switch(r)]
        assert len(switches) == 2

        first_sw, second_sw = switches
        assert first_sw.entry.get("actor") == human_actor
        assert dict(first_sw.entry.get("from")) == {"mode": "full"}
        assert dict(first_sw.entry.get("to")) == {"mode": "workspace"}
        first_headline = first_sw.entry.get("text")
        assert "The user changed these session settings.\n- mode: full → workspace" in first_headline
        assert "O.N.E." not in first_headline
        assert "network" not in first_headline

        assert second_sw.entry.get("actor") == one_actor
        assert dict(second_sw.entry.get("from")) == {"network": "off"}
        assert dict(second_sw.entry.get("to")) == {"network": "on"}
        second_headline = second_sw.entry.get("text")
        assert "O.N.E. changed these session settings.\n- network: off → on" in second_headline
        assert "the user changed" not in second_headline
        assert "mode" not in second_headline

        # timeline.running_with and replay both reflect the final settings and per-actor notes.
        active = timeline.running_with(records)
        assert active["mode"] == "workspace"
        assert active["network"] == "on"
        replayed_texts = [entries.project(e) or "" for e in replay.replay(records)]
        assert any("The user changed these session settings.\n- mode:" in t for t in replayed_texts)
        assert any("O.N.E. changed these session settings.\n- network:" in t for t in replayed_texts)
    finally:
        runtime.stop()
        runtime.store.close()


def test_extraneous_expected_seq_on_fork_still_claims_idempotency_before_mutation(
    make_runtime, paths, tmp_path, monkeypatch,
):
    """Finding #10: an extraneous expected_seq on session/fork must NOT enable
    deferred claiming; claim_reply commits BEFORE runtime.fork runs so a crash
    before keep_reply returns CUT_OFF on retry without creating a second fork."""
    ws = tmp_path / "ws_fork_claim"
    ws.mkdir()
    runtime = make_runtime({"ForkMe": ScriptedModel([{"content": "ok"}])})
    server = Server(runtime, paths)
    runtime.start()
    try:
        sid = send(runtime, "ForkMe", workspace=str(ws))["session"]
        assert runtime.wait(timeout=10.0)
        before_sids = set(runtime.store.session_ids())

        claim_seen_during_fork = []
        orig_fork = runtime.fork

        def spy_fork(*args, **kwargs):
            row = runtime.store.message_reply("fork-extra-seq")
            claim_seen_during_fork.append(row["state"] if row is not None else None)
            return orig_fork(*args, **kwargs)

        monkeypatch.setattr(runtime, "fork", spy_fork)
        orig_keep = runtime.store.keep_reply

        def crash_keep(msg_id, reply):
            if msg_id == "fork-extra-seq":
                raise RuntimeError("simulated_crash_before_keep_reply")
            return orig_keep(msg_id, reply)

        monkeypatch.setattr(runtime.store, "keep_reply", crash_keep)

        fork_req = {
            "message": "session/fork",
            "id": "fork-extra-seq",
            "session": sid,
            "source": "cli",
            "expected_seq": 0,
        }
        with pytest.raises(RuntimeError, match="simulated_crash_before_keep_reply"):
            server.reply_to("session/fork", fork_req, version.PROTOCOL)

        # claim_reply was ALREADY committed as 'running' BEFORE runtime.fork executed!
        assert claim_seen_during_fork == ["running"]
        after_first = set(runtime.store.session_ids())
        assert len(after_first - before_sids) == 1

        # Simulate server restart (marks running claims cut_off) and retry the same id.
        # Because session/fork persists its reply inside add_session's SQLite transaction,
        # retry replays the original fork cleanly instead of CUT_OFF with zero duplicate forks.
        monkeypatch.setattr(runtime.store, "keep_reply", orig_keep)
        server.message_replies.start()
        retry = server.reply_to("session/fork", fork_req, version.PROTOCOL)
        created_sid = next(iter(after_first - before_sids))
        assert retry["ok"] is True
        assert retry.get("replayed") is True
        assert retry["session"]["id"] == created_sid
        # Zero second fork created!
        assert set(runtime.store.session_ids()) == after_first
    finally:
        runtime.stop()
        runtime.store.close()


def test_unscoped_attachment_receipt_cannot_be_replayed_or_claimed(
    paths, tmp_path,
):
    """P0 #10: legacy transport-only ('local'/'relayed') staged attachments have
    ambiguous ownership and must NOT be listed, read, or claimed by any principal
    (human or non-user), returning an explicit refusal instructing restaging,
    while newly staged actor-owned attachments succeed cleanly."""
    from components.attachments.service import AttachmentsService

    ws = tmp_path / "ws_v2_att"
    ws.mkdir()
    sample = ws / "notes.txt"
    sample.write_text("hello pre-upgrade attachment\n")

    def session(sid_arg, info, log=None, ask=PARK):
        return assembly.server_session(
            paths, sid_arg, info, log=log, ask=ask,
            client=ScriptedModel([{"content": "Got actor-owned attachment."}]),
            instructions=None, workspace=ws, workspace_writes=True,
            limits={"model_retry_seconds": 0},
        )

    runtime = build_runtime(
        paths, session, model="scripted", services=(AttachmentsService(),),
    )
    server = Server(runtime, paths)
    runtime.start()
    try:
        att_service = runtime.services["attachments"]

        # Seed a pre-upgrade staged attachment with legacy owner_key="local" + v2: receipt.
        staged_local = att_service.store.add_host_file(
            runtime.store, str(sample), owner_key="local",
        )
        aid_local = staged_local["attachment_id"]
        add_req_local = {
            "message": "attachment/add",
            "id": "v2-att-add-local",
            "path": str(sample),
            "source": "cli",
        }
        v2_digest_local = v2_request_hash(add_req_local, relayed=False)
        runtime.store.claim_reply("v2-att-add-local", "attachment/add", v2_digest_local)
        runtime.store.keep_reply(
            "v2-att-add-local",
            json.dumps({"ok": True, "attachment": staged_local}),
        )

        relayed_user = Principal(relayed=True, actor=attribution.DEFAULT_USER_ACTOR)
        mcp_caller = Principal(relayed=False, actor=attribution.Actor("caller", "mcp", "MCP"))
        unknown_caller = Principal(relayed=False, actor=attribution.UNKNOWN_CALLER_ACTOR)
        local_user = Principal(relayed=False, actor=attribution.DEFAULT_USER_ACTOR)

        # Cross-transport and non-user callers remain refused on v2 receipt replay.
        for bad_principal in (local_user, relayed_user, mcp_caller, unknown_caller):
            bad_replay = server.reply_to(
                "attachment/add", add_req_local, version.PROTOCOL, principal=bad_principal,
            )
            assert bad_replay["ok"] is False

        # NO principal (not even a verified local human) may read, list, or claim
        # an ambiguous legacy owner_key="local" staged row.
        for caller_principal, caller_source in (
            (local_user, "cli"),
            (relayed_user, "web"),
            (mcp_caller, "mcp"),
            (unknown_caller, "other-tool"),
        ):
            refused_get = server.reply_to(
                "attachment/get",
                {"message": "attachment/get", "attachment_id": aid_local, "source": caller_source},
                version.PROTOCOL,
                principal=caller_principal,
            )
            assert refused_get["ok"] is False
            assert "restaged" in refused_get["error"].lower()

            refused_read = server.reply_to(
                "attachment/read",
                {"message": "attachment/read", "attachment_id": aid_local, "source": caller_source},
                version.PROTOCOL,
                principal=caller_principal,
            )
            assert refused_read["ok"] is False
            assert "restaged" in refused_read["error"].lower()

            listed = server.reply_to(
                "attachment/list",
                {"message": "attachment/list", "include_staged": True, "source": caller_source},
                version.PROTOCOL,
                principal=caller_principal,
            )
            assert listed["ok"] is True
            assert not any(a["attachment_id"] == aid_local for a in listed["attachments"])

            refused_claim = server.reply_to(
                "session/send_with_attachments",
                {
                    "message": "session/send_with_attachments",
                    "id": f"refused-legacy-local-{caller_source}",
                    "text": "try claim legacy",
                    "source": caller_source,
                    "workspace": str(ws),
                    "attachments": [aid_local],
                },
                version.PROTOCOL,
                principal=caller_principal,
            )
            assert refused_claim["ok"] is False
            assert "restaged" in refused_claim["error"].lower()

        # Legacy owner_key="relayed" is likewise refused for both local and relayed humans.
        staged_relayed = att_service.store.add_host_file(
            runtime.store, str(sample), owner_key="relayed",
        )
        aid_relayed = staged_relayed["attachment_id"]
        for caller_principal, caller_source in (
            (local_user, "cli"),
            (relayed_user, "web"),
        ):
            refused_relayed_get = server.reply_to(
                "attachment/get",
                {"message": "attachment/get", "attachment_id": aid_relayed, "source": caller_source},
                version.PROTOCOL,
                principal=caller_principal,
            )
            assert refused_relayed_get["ok"] is False
            assert "restaged" in refused_relayed_get["error"].lower()

            listed_relayed = server.reply_to(
                "attachment/list",
                {"message": "attachment/list", "include_staged": True, "source": caller_source},
                version.PROTOCOL,
                principal=caller_principal,
            )
            assert listed_relayed["ok"] is True
            assert not any(a["attachment_id"] == aid_relayed for a in listed_relayed["attachments"])

            refused_relayed_claim = server.reply_to(
                "session/send_with_attachments",
                {
                    "message": "session/send_with_attachments",
                    "id": f"refused-legacy-relayed-{caller_source}",
                    "text": "try claim relayed legacy",
                    "source": caller_source,
                    "workspace": str(ws),
                    "attachments": [aid_relayed],
                },
                version.PROTOCOL,
                principal=caller_principal,
            )
            assert refused_relayed_claim["ok"] is False
            assert "restaged" in refused_relayed_claim["error"].lower()

        # Restaging under an actor-scoped owner_key lists, reads, and claims cleanly.
        restaged = server.reply_to(
            "attachment/add",
            {"message": "attachment/add", "id": "restage-1", "path": str(sample), "source": "cli"},
            version.PROTOCOL,
            principal=local_user,
        )
        assert restaged["ok"] is True
        new_aid = restaged["attachment"]["attachment_id"]
        ok_list = server.reply_to(
            "attachment/list",
            {"message": "attachment/list", "include_staged": True, "source": "cli"},
            version.PROTOCOL,
            principal=local_user,
        )
        assert ok_list["ok"] is True
        assert any(a["attachment_id"] == new_aid for a in ok_list["attachments"])
        ok_claim = server.reply_to(
            "session/send_with_attachments",
            {
                "message": "session/send_with_attachments",
                "id": "human-claim-restaged",
                "text": "Inspect restaged file",
                "source": "cli",
                "workspace": str(ws),
                "attachments": [new_aid],
            },
            version.PROTOCOL,
            principal=local_user,
        )
        assert ok_claim["ok"] is True
        assert ok_claim["admitted"] is True
        assert runtime.wait(timeout=10.0)
    finally:
        runtime.stop()
        runtime.store.close()


def test_unfinished_targeted_stop_recovers_stopped_true_after_store_finish_marks_done(
    paths, tmp_path, monkeypatch,
):
    """When a targeted stop commits `admit_stop` (no queued follow-ups) and
    `store.finish` / `stops_done` marks the stop row `'done'` before
    `save_stop_result` runs, retrying the stop must recover `stopped: True`."""
    from server.admission import Message

    ws = tmp_path / "ws_targeted_done_recover"
    ws.mkdir()
    cli_principal = Principal(relayed=False, actor=attribution.DEFAULT_USER_ACTOR)
    entered = threading.Event()
    release = threading.Event()

    class HoldModel(ScriptedModel):
        def create(self, *args, **kwargs):
            entered.set()
            release.wait(10.0)
            return super().create(*args, **kwargs)

    model = HoldModel([{"content": "done"}])

    def session(sid_arg, info, log=None, ask=PARK):
        return assembly.server_session(
            paths, sid_arg, {**info, "confinement": None}, log=log, ask=ask,
            client=model, instructions=None, workspace=ws, workspace_writes=True,
            limits={"model_retry_seconds": 0},
        )

    runtime = build_runtime(paths, session, model="scripted")
    runtime.start()
    try:
        sid = runtime.start_session({
            "title": "ConfinedTargeted", "source": "cli", "mode": "readOnly",
            "network": "off", "model": "scripted", "workspace": str(ws),
        })
        runtime.store.update_session(sid, confinement="read-only")
        runtime.admit(Message(id="t-done-1", text="go", session=sid, source="cli"))
        assert entered.wait(5.0)

        # Simulate crash right before save_stop_result after turn finishes and marks stop 'done'.
        orig_save = runtime.store.save_stop_result

        def crash_save(*args, **kwargs):
            raise RuntimeError("simulated crash before save_stop_result")

        monkeypatch.setattr(runtime.store, "save_stop_result", crash_save)
        threading.Timer(0.05, release.set).start()
        with pytest.raises(RuntimeError, match="simulated crash before save_stop_result"):
            runtime.stop_turn(
                sid, "stop-done-1", "cli", turn="t-done-1", principal=cli_principal,
            )
        monkeypatch.setattr(runtime.store, "save_stop_result", orig_save)
        assert runtime.wait(timeout=5.0)

        # Verify the stop row is already marked 'done' with no 'result' yet.
        stop_row = next(r for r in runtime.store.rows(sid) if r["id"] == "stop-done-1")
        assert stop_row["status"] == "done"
        assert "result" not in json.loads(stop_row["payload"])

        # Retrying recovers stopped=True and persists the finalized receipt.
        recovered = runtime.stop_turn(
            sid, "stop-done-1", "cli", turn="t-done-1", principal=cli_principal,
        )
        assert recovered == {
            "stopped": True,
            "withdrawn": [],
            "stopped_descendants": [],
            "settled": True,
        }
        saved_row = next(r for r in runtime.store.rows(sid) if r["id"] == "stop-done-1")
        assert json.loads(saved_row["payload"])["result"] == recovered
    finally:
        release.set()
        runtime.wait(timeout=5.0)
        runtime.stop()
        runtime.store.close()


def test_project_set_expected_seq_serializes_with_ordinary_running_turn_log_writer(
    paths, tmp_path, monkeypatch,
):
    """P0 #9: when an ordinary running-turn log writer appends N+1 right after
    `_side_record`'s initial `check_expected_seq(N)` and before `log.append_if_seq`,
    `session/project_set(expected_seq=N)` returns `seq_advanced` with ZERO claim
    row and ZERO log append (never commits at N+2), while a non-raced call commits
    strictly at N+1."""
    from components.projects import entries as projects_entries, service as projects_service, store as projects_store

    ws = tmp_path / "ws_proj_seq_race"
    ws.mkdir()
    proj_dir = tmp_path / "proj_race_target"
    proj_dir.mkdir()
    in_turn = threading.Event()
    release_turn = threading.Event()

    class HoldModel(ScriptedModel):
        def create(self, *args, **kwargs):
            in_turn.set()
            assert release_turn.wait(10.0)
            return super().create(*args, **kwargs)

    model = HoldModel([
        {"content": "Turn 1 done."},
        {"content": "Turn 2 done."},
    ])

    def session(sid_arg, info, log=None, ask=PARK):
        return assembly.server_session(
            paths, sid_arg, info, log=log, ask=ask, client=model,
            instructions=None, workspace=ws, workspace_writes=True,
            limits={"model_retry_seconds": 0},
        )

    runtime = build_runtime(
        paths, session, model="scripted",
        services=(projects_service.ProjectsService(),),
    )
    server = Server(runtime, paths)
    runtime.start()
    try:
        proj = projects_store.add_project(
            paths.projects, str(proj_dir), name="RaceProj",
        )
        # First finish Turn 1 cleanly so the log has a header.
        release_turn.set()
        sid = send(runtime, "Turn 1", title="ProjRace", workspace=str(ws))["session"]
        assert runtime.wait(timeout=10.0)

        # Start Turn 2 and hold it inside model.create so state.runner is active
        # and harness.log is open and locked by the running turn.
        in_turn.clear()
        release_turn.clear()
        send(runtime, "Turn 2", session=sid, msg_id="proj-race-t2")
        assert in_turn.wait(5.0)

        state = runtime.state(sid)
        assert state.harness is not None
        live_log = state.harness.log
        seq_n = live_log.last_record().seq

        # Inject an ordinary log writer appending N+1 right after `_side_record`'s
        # initial `check_expected_seq(seq_n)` returns None and BEFORE `append_if_seq`.
        orig_append_if_seq = live_log.append_if_seq
        raced = []

        def raced_append_if_seq(kind, /, **kwargs):
            if not raced:
                raced.append(1)
                # Ordinary writer appends N+1 outside state.lock (same path as core/loop.py).
                writer_box = {}

                def ordinary_write():
                    writer_box["rec"] = live_log.append(
                        "note", kind="ordinary", text="interleaved model write",
                    )

                t_writer = threading.Thread(target=ordinary_write)
                t_writer.start()
                t_writer.join(5.0)
                assert writer_box["rec"].seq == seq_n + 1
            return orig_append_if_seq(kind, **kwargs)

        monkeypatch.setattr(live_log, "append_if_seq", raced_append_if_seq)

        raced_reply = server.reply_to(
            "session/project_set",
            {
                "message": "session/project_set",
                "id": "proj-set-raced-n",
                "session": sid,
                "project_id": proj.project_id,
                "expected_seq": seq_n,
                "source": "cli",
            },
            version.PROTOCOL,
        )
        assert raced == [1]
        assert raced_reply["ok"] is True
        assert raced_reply["status"] == "seq_advanced"
        assert raced_reply["current_seq"] == seq_n + 1
        # Zero MessageReplies claim row written and zero session/project_set record appended.
        assert runtime.store.message_reply("proj-set-raced-n") is None
        recs_after_race = live_log.records()
        assert recs_after_race[-1].seq == seq_n + 1
        assert not any(
            r.entry.type == projects_entries.SESSION_PROJECT_SET_TYPE
            for r in recs_after_race
        )

        # Non-raced call with current seq N+1 commits strictly at N+2.
        ok_reply = server.reply_to(
            "session/project_set",
            {
                "message": "session/project_set",
                "id": "proj-set-exact-n1",
                "session": sid,
                "project_id": proj.project_id,
                "expected_seq": seq_n + 1,
                "source": "cli",
            },
            version.PROTOCOL,
        )
        assert ok_reply["ok"] is True
        assert ok_reply.get("status") != "seq_advanced"
        assert ok_reply["project_id"] == proj.project_id
        proj_records = [
            r for r in live_log.records()
            if r.entry.type == projects_entries.SESSION_PROJECT_SET_TYPE
        ]
        assert len(proj_records) == 1
        assert proj_records[0].seq == seq_n + 2
    finally:
        release_turn.set()
        runtime.wait(timeout=10.0)
        runtime.stop()
        runtime.store.close()


def test_stop_id_binds_source_and_refuses_legacy_targeted_vs_tree_mismatch(
    make_runtime, paths, tmp_path,
):
    """P1 #11: (a) reusing a stop msg_id with the same principal but a different
    `source` is refused; (b) retrying a legacy targeted stop row (turn='t1', no
    fingerprint) as a turn-less tree stop is refused rather than launching tree recovery."""
    ws = tmp_path / "ws_stop_source_and_legacy"
    ws.mkdir()
    runtime = make_runtime({"StopTest": ScriptedModel([{"content": "ok"}])})
    runtime.start()
    try:
        sid = send(runtime, "Hello", title="StopTest", workspace=str(ws))["session"]
        assert runtime.wait(timeout=10.0)
        user_principal = Principal(relayed=False, actor=attribution.DEFAULT_USER_ACTOR)

        # (a) Same msg_id + same principal + different source must be refused.
        first = runtime.stop_turn(
            sid, "stop-bind-source-1", "cli", principal=user_principal,
        )
        assert first["settled"] is True
        with pytest.raises(Refused, match="message id already used"):
            runtime.stop_turn(
                sid, "stop-bind-source-1", "tui", principal=user_principal,
            )

        # (b) Legacy targeted stop row (turn='t1', no fingerprint, unfinished) retried
        # without `turn` (tree stop) must be refused instead of triggering tree recovery.
        actor_dict = attribution.DEFAULT_USER_ACTOR.to_dict()
        legacy_payload = json.dumps({"turn": "t1", "admitted": True, "actor": actor_dict})
        runtime.store.write(
            lambda db: db.execute(
                "INSERT INTO inbox (id, session, kind, source, payload, status, created_at) "
                "VALUES (?, ?, 'stop', 'cli', ?, 'queued', 0.0)",
                ("legacy-targeted-stop-1", sid, legacy_payload),
            )
        )
        with pytest.raises(Refused, match="message id already used"):
            runtime.stop_turn(
                sid, "legacy-targeted-stop-1", "cli", turn=None, principal=user_principal,
            )
        # Row stays untouched (no tree recovery result written).
        row = next(r for r in runtime.store.rows(sid) if r["id"] == "legacy-targeted-stop-1")
        assert "result" not in json.loads(row["payload"])
    finally:
        runtime.stop()
        runtime.store.close()


def test_pre_turn_one_switch_attribution_and_chronological_contiguous_grouping(
    make_runtime, paths, tmp_path,
):
    """P1 #12: (a) pre-Turn-1 `session/set` by a named caller preserves its
    attribution durably on Turn 1; (b) `User -> O.N.E. -> User` edits across 3
    distinct fields emit 3 switch records in exact chronological order."""
    ws = tmp_path / "ws_switch_order"
    ws.mkdir()
    one_actor = {"kind": "caller", "id": "one", "label": "O.N.E."}
    human_actor = attribution.DEFAULT_USER_ACTOR.to_dict()
    model = ScriptedModel([
        {"content": "Turn 1 done."},
        {"content": "Turn 2 done."},
    ])
    runtime = make_runtime({"SwitchOrder": model})
    server = Server(runtime, paths)
    runtime.start()
    try:
        # (a) Start session without a turn, then O.N.E. edits mode before Turn 1.
        started = server.reply_to("session/start", {
            "message": "session/start",
            "id": "sw-start-1",
            "title": "SwitchOrder",
            "mode": "readOnly",
            "network": "off",
            "source": "cli",
            "workspace": str(ws),
        }, version.PROTOCOL)
        assert started["ok"] is True
        sid = started["session"]
        assert list(runtime.read_records(sid)) == []

        pre_set = server.reply_to("session/set", {
            "message": "session/set",
            "id": "sw-pre-turn-1",
            "session": sid,
            "mode": "workspace",
            "source": "one",
            "actor": one_actor,
        }, version.PROTOCOL)
        assert pre_set["ok"] is True

        r1 = server.reply_to("session/submit", {
            "message": "session/submit",
            "id": "sw-turn-1",
            "session": sid,
            "text": "First turn",
            "source": "cli",
        }, version.PROTOCOL)
        assert r1["ok"] is True
        assert runtime.wait(timeout=10.0)

        recs_after_t1 = runtime.read_records(sid)
        pre_switches = [r for r in recs_after_t1 if timeline.is_switch(r)]
        assert len(pre_switches) == 1
        assert pre_switches[0].entry.get("actor") == one_actor
        assert dict(pre_switches[0].entry.get("from")) == {"mode": "readOnly"}
        assert dict(pre_switches[0].entry.get("to")) == {"mode": "workspace"}
        assert "O.N.E. changed these session settings.\n- mode: readOnly → workspace" in pre_switches[0].entry.get("text")

        # (b) Before Turn 2: User sets mode, O.N.E. sets network, User sets thinking_effort.
        assert server.reply_to("session/set", {
            "message": "session/set",
            "id": "sw-t2-1",
            "session": sid,
            "mode": "full",
            "source": "cli",
        }, version.PROTOCOL)["ok"] is True
        assert server.reply_to("session/set", {
            "message": "session/set",
            "id": "sw-t2-2",
            "session": sid,
            "network": "on",
            "source": "one",
            "actor": one_actor,
        }, version.PROTOCOL)["ok"] is True
        assert server.reply_to("session/set", {
            "message": "session/set",
            "id": "sw-t2-3",
            "session": sid,
            "thinking_effort": "low",
            "source": "cli",
        }, version.PROTOCOL)["ok"] is True

        r2 = server.reply_to("session/submit", {
            "message": "session/submit",
            "id": "sw-turn-2",
            "session": sid,
            "text": "Second turn",
            "source": "cli",
        }, version.PROTOCOL)
        assert r2["ok"] is True
        assert runtime.wait(timeout=10.0)

        recs_after_t2 = runtime.read_records(sid)
        t2_switches = [
            r for r in recs_after_t2
            if timeline.is_switch(r) and r.seq > pre_switches[0].seq
        ]
        assert len(t2_switches) == 3
        assert t2_switches[0].entry.get("actor") == human_actor
        assert dict(t2_switches[0].entry.get("to")) == {"mode": "full"}
        assert t2_switches[1].entry.get("actor") == one_actor
        assert dict(t2_switches[1].entry.get("to")) == {"network": "on"}
        assert t2_switches[2].entry.get("actor") == human_actor
        assert dict(t2_switches[2].entry.get("to")) == {"thinking_effort": "low"}
    finally:
        runtime.stop()
        runtime.store.close()


def test_session_fork_stamps_authenticated_caller_as_commissioned_by(
    make_runtime, paths, tmp_path,
):
    """P1 #13: when a caller principal forks a human-commissioned session via
    `session/fork`, the forked session's `commissioned_by` records the caller
    actor rather than inheriting the human."""
    ws = tmp_path / "ws_fork_caller"
    ws.mkdir()
    human_actor = attribution.DEFAULT_USER_ACTOR.to_dict()
    one_actor = {"kind": "caller", "id": "one", "label": "O.N.E."}
    one_principal = Principal(
        relayed=False, actor=attribution.Actor("caller", "one", "O.N.E."),
    )
    runtime = make_runtime({"ForkParent": ScriptedModel([{"content": "Turn 1."}])})
    server = Server(runtime, paths)
    runtime.start()
    try:
        started = server.reply_to("session/submit", {
            "message": "session/submit",
            "id": "fork-parent-t1",
            "text": "Start human session",
            "title": "ForkParent",
            "source": "cli",
            "workspace": str(ws),
        }, version.PROTOCOL)
        assert started["ok"] is True
        parent_sid = started["session"]
        assert runtime.wait(timeout=10.0)
        assert json.loads(runtime.store.session(parent_sid)["commissioned_by"]) == human_actor

        forked = server.reply_to(
            "session/fork",
            {
                "message": "session/fork",
                "id": "fork-by-one-1",
                "session": parent_sid,
                "source": "one",
            },
            version.PROTOCOL,
            principal=one_principal,
        )
        assert forked["ok"] is True
        child_sid = forked["session"]["id"]
        assert forked["session"]["commissioned_by"] == one_actor
        assert json.loads(runtime.store.session(child_sid)["commissioned_by"]) == one_actor
        header = runtime.read_records(child_sid)[0]
        assert header.entry.get("row")["commissioned_by"] == one_actor
    finally:
        runtime.stop()
        runtime.store.close()
