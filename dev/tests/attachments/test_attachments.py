"""Attachments core: blobs, leases, auth, Protocol 8 fail-closed, lifecycle, GC."""

from operating_system.linux import sandbox as linux
import base64
import json
import os
import socket
import stat
import threading
import time
from pathlib import Path

import pytest

import assembly
from client.connection import Connection, ProtocolError
from components.attachments.entries import ATTACHMENT_TYPE, make_attachment_entry
from components.attachments.store import (
    MAX_CHUNK_BYTES,
    MAX_LINK_NAME_BYTES,
    AttachmentStore,
    safe_link_name,
)
from components.permissions.modes import MODES
from components.sandbox import sandbox as sandbox_mod
from core import entries
from dev.evalkit.scripted import ScriptedModel
from paths import Paths
from protocol import version
from server import runtime as rt
from server import trash
from server.main import build_runtime
from server.server import Server
from server.services import Principal
from server.session_actions import title
from sessions.log import Log


@pytest.fixture
def env(paths, tmp_path):
    paths.make()
    ws = tmp_path / "workspace"
    ws.mkdir()
    return paths, ws


def _start_server(paths, make_session=None, *, config=None, **service_options):
    runtime = build_runtime(
        paths, make_session=make_session, config=config, **service_options,
    )
    srv = Server(runtime, paths, server_idle_minutes=60)
    ready = threading.Event()
    thread = threading.Thread(target=srv.serve, args=(ready,), daemon=True)
    thread.start()
    assert ready.wait(10)
    return srv, runtime, thread


def _stop_server(srv, thread):
    srv.stop("stopped")
    thread.join(10)


def _raw_socket(paths, payload):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.settimeout(10)
        conn.connect(str(paths.socket))
        conn.sendall((json.dumps(payload) + "\n").encode())
        with conn.makefile(encoding="utf-8") as stream:
            return json.loads(stream.readline())


def _scripted_maker(paths, scripts, *, mode="workspace"):
    def make_session(sid, info, log=None, ask=None):
        client = scripts(sid, info) if callable(scripts) else ScriptedModel(scripts)
        return assembly.server_session(
            paths, sid, info, log=log, ask=ask, client=client,
            limits={"model_retry_seconds": 0},
        )
    return make_session


def test_title_empty_string_does_not_raise():
    assert title("") == ""
    assert title("   \n  ") == ""
    assert title("hello world") == "hello world"


def test_safe_link_name_sanitizes_and_bounds_utf8():
    assert safe_link_name("abc12345", "../../etc/passwd") == "abc12345-passwd"
    assert safe_link_name("abc12345", "..\\..\\secret.txt") == "abc12345-secret.txt"
    assert safe_link_name("abc12345", ".hidden") == "abc12345-hidden"
    assert safe_link_name("abc12345", "\x00\x01..\x7f") == "abc12345-file"
    long_name = ("a" * 300) + ".pdf"
    bounded = safe_link_name("abc12345", long_name)
    assert bounded.endswith(".pdf")
    assert len(bounded.encode("utf-8")) <= MAX_LINK_NAME_BYTES
    # Multibyte characters sanitize cleanly and respect UTF-8 byte budget.
    unicode_name = ("報告" * 100) + ".png"
    bounded_u = safe_link_name("abc12345", unicode_name)
    assert len(bounded_u.encode("utf-8")) <= MAX_LINK_NAME_BYTES
    assert bounded_u.endswith(".png")


def test_update_keeps_claimed_attachment_link_on_next_session_build(
    env, monkeypatch, update_interrupted_home,
):
    paths, workspace = env
    for first in (True, False):
        runtime = build_runtime(paths, _scripted_maker(paths, [{"content": "ready"}]), model="scripted")
        server = Server(runtime, paths)
        runtime.start()

        def request(path, payload, timeout):
            return server.reply_to(payload["message"], payload, version.PROTOCOL)

        monkeypatch.setattr("client.connection.request", request)
        try:
            connection = Connection(paths, source="cli")
            if first:
                meta = connection.upload_attachment("note.txt", b"saved attachment")
                sid = connection.send("read_file", workspace=str(workspace), model="scripted",
                                      attachments=[meta["attachment_id"]])["session"]
                store = runtime.services["attachments"].store
                blob = store.blob_path(meta["sha256"])
            else:
                assert not os.path.samefile(blob, backup / blob.relative_to(paths.home))
                assert os.path.samefile(blob, link)
                connection.send("read it again", session=sid)
            assert runtime.wait(timeout=5)
            assert runtime.read_branch(sid)[-1].entry.get("answer") == "ready"
            if first:
                link, = store.session_dir(sid).iterdir()
            assert os.path.samefile(blob, link)
        finally:
            server.wait_registry.close()
            runtime.stop()
            runtime.store.close()
        if first:
            backup = update_interrupted_home()
            assert os.path.samefile(backup / blob.relative_to(paths.home), backup / link.relative_to(paths.home))


def test_single_publish_0400_inode_preserved_and_chunked_roundtrip(env, tmp_path):
    paths, ws = env
    srv, runtime, thread = _start_server(
        paths, _scripted_maker(paths, [{"content": "ok"}]),
    )
    try:
        conn = Connection(paths, source="cli")
        hello = conn.hello()
        assert "attachments" in hello["features"]

        # Upload > 512 KiB in chunks and verify exact unmodified roundtrip.
        payload = (b"0123456789ABCDEF" * 40000) + b"secret-phrase-kept-raw"
        assert len(payload) > MAX_CHUNK_BYTES
        meta1 = conn.upload_attachment("big.bin", payload)
        assert meta1["size_bytes"] == len(payload)
        assert meta1["state"] == "staged"
        assert conn.read_attachment(meta1["attachment_id"]) == payload

        svc = runtime.services["attachments"]
        blob = svc.store.blob_path(meta1["sha256"])
        st1 = blob.stat()
        assert stat.S_IMODE(st1.st_mode) == 0o400

        # Hardlink before re-publishing the same content; inode must never orphan.
        link = tmp_path / "hardlink.bin"
        os.link(blob, link)
        meta2 = conn.upload_attachment("copy.bin", payload)
        assert meta2["sha256"] == meta1["sha256"]
        st2 = blob.stat()
        assert st2.st_ino == st1.st_ino
        assert os.path.samefile(blob, link)

        # Oversized chunk (> 512 KiB) is rejected.
        too_big = base64.b64encode(b"x" * (MAX_CHUNK_BYTES + 1)).decode("ascii")
        with pytest.raises(ProtocolError, match="exceeds"):
            conn.call({
                "message": "attachment/upload",
                "name": "huge.bin",
                "data": too_big,
                "final": True,
            })
    finally:
        _stop_server(srv, thread)


def test_soft_caps_unlimited_zero_and_concurrent_reservation(env, tmp_path):
    paths, ws = env
    limits_cfg = {"max_attachment_megabytes": 1, "max_attachment_store_megabytes": 2}
    srv, runtime, thread = _start_server(
        paths,
        _scripted_maker(paths, [{"content": "ok"}]),
        config=lambda: {**assembly.settings.DEFAULTS, **limits_cfg},
    )
    try:
        conn = Connection(paths, source="cli")
        # 1.2 MiB exceeds 1 MiB soft file cap.
        big_file = tmp_path / "over.bin"
        big_file.write_bytes(b"a" * (1200 * 1024))
        with pytest.raises(ProtocolError, match="soft limit"):
            conn.add_attachment(big_file)
        # Explicit allow_over_limit overrides soft cap.
        added = conn.add_attachment(big_file, allow_over_limit=True)
        assert added["size_bytes"] == 1200 * 1024

        # Store cap (2 MiB): already 1.2 MiB used; reserving 0.9 MiB fails.
        second = tmp_path / "second.bin"
        second.write_bytes(b"b" * (950 * 1024))
        with pytest.raises(ProtocolError, match="store limit"):
            conn.add_attachment(second)

        # Concurrent chunked upload reserves expected_size against store cap.
        first_chunk = conn.call({
            "message": "attachment/upload",
            "name": "part.bin",
            "expected_size": 700 * 1024,
            "offset": 0,
            "data": base64.b64encode(b"c" * 1024).decode("ascii"),
            "final": False,
        })
        uid = first_chunk["upload_id"]
        # With 1.2 MiB stored + 0.7 MiB reserved = 1.9 MiB, a 200 KiB add fails.
        small = tmp_path / "small.bin"
        small.write_bytes(b"d" * (200 * 1024))
        with pytest.raises(ProtocolError, match="store limit"):
            conn.add_attachment(small)
        # Aborting the pending upload releases its reservation.
        aborted = conn.call({
            "message": "attachment/upload", "upload_id": uid, "abort": True,
        })
        assert aborted["aborted"] is True
        ok_small = conn.add_attachment(small)
        assert ok_small["size_bytes"] == 200 * 1024

        # 0 means unlimited.
        limits_cfg["max_attachment_megabytes"] = 0
        limits_cfg["max_attachment_store_megabytes"] = 0
        ok_second = conn.add_attachment(second)
        assert ok_second["size_bytes"] == 950 * 1024
    finally:
        _stop_server(srv, thread)


def test_principal_auth_local_only_add_and_idempotency_isolation(env, tmp_path):
    paths, ws = env
    srv, runtime, thread = _start_server(
        paths, _scripted_maker(paths, [{"content": "ok"}]),
    )
    try:
        local_file = tmp_path / "note.txt"
        local_file.write_text("hello local")

        # A credentialed relay can have no client PID and is still a relay.
        relayed = Connection(paths, source="browser", relayed=True)
        with pytest.raises(ProtocolError, match="local"):
            relayed.add_attachment(local_file)

        cookie_web = Connection(paths, source="web")
        with pytest.raises(ProtocolError, match="local"):
            cookie_web.add_attachment(local_file)

        # Direct local client can stage via attachment/add.
        local = Connection(paths, source="cli")
        staged = local.add_attachment(local_file)
        aid = staged["attachment_id"]

        # Relayed principal cannot read or claim local's staged attachment.
        with pytest.raises(ProtocolError, match="another caller"):
            relayed.read_attachment(aid)
        with pytest.raises(ProtocolError, match="another caller"):
            relayed.send("steal", workspace=str(ws), attachments=[aid])

        # Idempotency cache isolates principals: same message id from another
        # principal must NOT replay the first principal's cached reply.
        msg_id = "shared-upload-id-1"
        req = {
            "protocol": version.PROTOCOL,
            "message": "attachment/upload",
            "id": msg_id,
            "name": "x.txt",
            "data": base64.b64encode(b"hello").decode("ascii"),
            "final": True,
            "source": "cli",
        }
        first = _raw_socket(paths, req)
        assert first["ok"] is True
        replay_same = _raw_socket(paths, req)
        assert replay_same["ok"] is True and replay_same.get("replayed") is True
        other_principal = _raw_socket(paths, {**req, "source": "web"})
        assert other_principal["ok"] is False
        assert "another request" in other_principal["error"]
    finally:
        _stop_server(srv, thread)


def test_staging_lease_expiry_and_fail_closed_protocol8(env, tmp_path):
    paths, ws = env
    srv, runtime, thread = _start_server(
        paths,
        _scripted_maker(paths, [{"content": "ok"}]),
        attachment_lease_seconds=0.05,
    )
    try:
        conn = Connection(paths, source="cli")
        staged = conn.upload_attachment("ephemeral.txt", b"temp")
        aid = staged["attachment_id"]
        time.sleep(0.08)
        with pytest.raises(ProtocolError, match="expired"):
            conn.read_attachment(aid)
        with pytest.raises(ProtocolError, match="expired"):
            conn.send("hi", workspace=str(ws), attachments=[aid])
        pruned = conn.prune_attachments()
        assert pruned["expired_staged"] >= 1
        assert pruned["removed_blobs"] >= 1
    finally:
        _stop_server(srv, thread)

    # Server without AttachmentsService fails closed on *_with_attachments
    # without admitting any text.
    bare_paths = Paths(tmp_path / "bare-home")
    bare_paths.make()
    bare_rt = rt.Runtime(bare_paths, None, tuple(MODES))
    bare_srv = Server(bare_rt, bare_paths)
    reply = bare_srv.answer({
        "message": "session/send_with_attachments",
        "id": "m1",
        "text": "must not admit",
        "source": "cli",
        "attachments": ["att_1234"],
    })
    assert reply["ok"] is False
    assert bare_rt.store.sessions() == []


def test_turn_lifecycle_attachment_only_steer_stop_rewind_fork_trash_rebuild(
    env, tmp_path
):
    paths, ws = env
    gate = threading.Event()
    entered = threading.Event()

    def scripted_factory(sid, info):
        class SlowFirstTurn(ScriptedModel):
            def create(self, **kwargs):
                if not entered.is_set():
                    entered.set()
                    gate.wait(5)
                return super().create(**kwargs)

        return SlowFirstTurn([
            {"content": "saw attachment 1"},
            {"content": "saw turn 2"},
            {"content": "saw turn 3"},
        ])

    srv, runtime, thread = _start_server(
        paths, _scripted_maker(paths, scripted_factory),
    )
    try:
        conn = Connection(paths, source="cli")
        f1 = tmp_path / "report.txt"
        f1.write_text("first attachment body")
        f2 = tmp_path / "steer.txt"
        f2.write_text("second attachment body")
        f3 = tmp_path / "turn2.txt"
        f3.write_text("third attachment body")
        att1 = conn.add_attachment(f1)
        att2 = conn.add_attachment(f2)
        att3 = conn.add_attachment(f3)

        # Attachment-only new session (blank text) succeeds with filename title.
        ack = conn.send(
            "",
            workspace=str(ws),
            model="scripted",
            attachments=[att1["attachment_id"]],
        )
        sid = ack["session"]
        assert ack["admitted"] is True
        info = runtime.store.session(sid)
        assert info["title"] == "report.txt"

        # Wait until turn 1 starts, then queue a follow-up with attachment and stop.
        assert entered.wait(5)
        q_ack = conn.send(
            "queued with file", session=sid, when_busy="queue",
            attachments=[att2["attachment_id"]],
        )
        assert q_ack["handled_as"] == "queued"
        stop_reply = conn.stop(sid)
        assert stop_reply["stopped"] is True
        assert any(
            item["id"] == q_ack["id"]
            and item.get("attachments") == [att2["attachment_id"]]
            for item in stop_reply["withdrawn"]
        )
        gate.set()
        assert runtime.wait(timeout=10)

        # Turn 1's user record has attachments/file child with origin=None -> "user".
        records = Log(paths.sessions / f"{sid}.jsonl").branch()
        user1 = next(r for r in records if r.entry.type == "chat/user_message")
        assert user1.entry.entries
        att_child = user1.entry.entries[0]
        assert att_child.type == ATTACHMENT_TYPE
        assert att_child.origin is None
        assert att_child.get("attachment_id") == att1["attachment_id"]
        assert Path(att_child.get("path")).is_file()

        # session/user_messages gives non-blank filename label + attachment IDs.
        ums = conn.user_messages(sid)
        assert ums[0]["text"] == "report.txt"
        assert ums[0]["attachments"] == [att1["attachment_id"]]

        # Send turn 2 with att3 so parent has att1 (turn 1) and att3 (turn 2).
        conn.send(
            "turn two", session=sid, attachments=[att3["attachment_id"]],
        )
        assert runtime.wait(timeout=10)
        ums2 = conn.user_messages(sid)
        turn2_seq = ums2[0]["seq"]
        assert ums2[0]["attachments"] == [att3["attachment_id"]]

        # Fork at turn 2: child gets ONLY prefix (att1), NEVER att3!
        forked = conn.fork(sid, seq=turn2_seq)
        child_sid = forked["session"]["id"]
        assert forked["attachments"] == [att3["attachment_id"]]
        child_list = conn.list_attachments(session=child_sid)
        assert [a["attachment_id"] for a in child_list] == [att1["attachment_id"]]
        with pytest.raises(ProtocolError, match="not attached"):
            conn.get_attachment(att3["attachment_id"], session=child_sid)
        child_dir = paths.state / "attachments" / "sessions" / child_sid
        assert any("report.txt" in p.name for p in child_dir.iterdir())
        assert not any("turn2.txt" in p.name for p in child_dir.iterdir())

        # Copied attachments/file path in child log points inside child_sid,
        # NOT parent_sid, and remains valid on disk even after parent is deleted.
        child_records = Log(paths.sessions / f"{child_sid}.jsonl").branch()
        child_user = next(
            r for r in child_records if r.entry.type == "chat/user_message"
        )
        child_att_path = Path(child_user.entry.entries[0].get("path"))
        assert child_att_path.parent == child_dir
        assert child_att_path.read_text() == "first attachment body"

        # Rewind parent to turn 2 restores attachment IDs.
        rewound = conn.rewind(sid, turn2_seq)
        assert rewound["text"] == "turn two"
        assert rewound["attachments"] == [att3["attachment_id"]]

        # Delete parent first: child's copied attachment path stays intact!
        conn.delete(sid)
        assert child_att_path.is_file()
        assert child_att_path.read_text() == "first attachment body"

        # Now delete child session: read permission revoked immediately,
        # while trashed_attachments retains blob across default prune.
        conn.delete(child_sid)
        assert not child_dir.exists()
        with pytest.raises(ProtocolError):
            conn.get_attachment(att1["attachment_id"], session=child_sid)
        with pytest.raises(ProtocolError, match="no longer accessible"):
            conn.read_attachment(att3["attachment_id"])
        svc = runtime.services["attachments"]
        blob3 = svc.store.blob_path(att3["sha256"])
        # Default prune retains trashed blob!
        conn.prune_attachments()
        assert blob3.is_file()
        # Explicit include_trashed=True reclaims the trashed blob.
        pruned = conn.prune_attachments(include_trashed=True)
        assert pruned["trashed_pruned"] >= 1
        assert not blob3.exists()
    finally:
        _stop_server(srv, thread)


def test_missing_workspace_crash_fallback_and_rebuild(env, tmp_path):
    paths, ws = env
    vanish = tmp_path / "vanish"
    vanish.mkdir()
    srv, runtime, thread = _start_server(
        paths, _scripted_maker(paths, [{"content": "ok"}]),
    )
    try:
        conn = Connection(paths, source="cli")
        att = conn.upload_attachment("pic.png", b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)
        # First turn establishes session; then delete workspace before turn 2.
        ack = conn.send(
            "start", workspace=str(vanish), model="scripted",
            attachments=[att["attachment_id"]],
        )
        sid = ack["session"]
        assert runtime.wait(timeout=10)
        vanish.rmdir()
        att2 = conn.upload_attachment("gone.txt", b"missing ws attachment")
        conn.send("second", session=sid, attachments=[att2["attachment_id"]])
        assert runtime.wait(timeout=10)
        records = Log(paths.sessions / f"{sid}.jsonl").branch()
        users = [r for r in records if r.entry.type == "chat/user_message"]
        assert len(users) == 2
        assert users[1].entry.entries[0].get("attachment_id") == att2["attachment_id"]

        # Wipe attachment DB rows and verify Service.rebuild re-indexes from log.
        runtime.store.write(lambda db: db.execute(
            "DELETE FROM session_attachments WHERE session = ?", (sid,),
        ))
        assert conn.list_attachments(session=sid) == []
        svc = runtime.services["attachments"]
        runtime.store.write(lambda db: svc.rebuild(db, sid, records))
        rebuilt = conn.list_attachments(session=sid)
        assert {a["attachment_id"] for a in rebuilt} == {
            att["attachment_id"], att2["attachment_id"],
        }
    finally:
        _stop_server(srv, thread)


def test_sandbox_environment_line_and_attachment_origin(tmp_path):
    att_dir = tmp_path / "attachments" / "s1"
    att_dir.mkdir(parents=True)
    box = sandbox_mod.Sandbox(
        tmp_path / "ws",
        private=(tmp_path / "home",),
        shown=(att_dir,),
        own_attachments=att_dir,
    )
    line = box.environment_line()
    assert str(att_dir) in line
    assert "read-only" in line

    child = make_attachment_entry(
        "att_deadbeef",
        name="12345.txt",
        media_type="text/plain",
        size_bytes=42,
        sha256="a" * 64,
    )
    assert child.origin is None
    # Parent user entry + origin=None child validates under walk().
    parent = entries.make(
        "user_message",
        id="u1",
        origin="user",
        created_at="2026-11-24T00:00:00+00:00",
        fields={"text": "hi"},
        entries=(child,),
    )
    walked = list(entries.walk(parent))
    assert walked[1][0] is child and walked[1][1] == "user"


def test_steer_ask_reply_and_crash_fallback_preserve_attachments(env, tmp_path):
    paths, ws = env
    # 1. Steer mid-turn preserves attachments/file child on steered user record.
    steer_ready = threading.Event()
    steer_release = threading.Event()
    calls = {"n": 0}

    def steer_script(sid, info):
        class SteerModel(ScriptedModel):
            def create(self, **kwargs):
                calls["n"] += 1
                if calls["n"] == 1:
                    steer_ready.set()
                    steer_release.wait(5)
                return super().create(**kwargs)

        return SteerModel([
            {"tools": [("read_file", {"path": str(ws / "a.txt")})]},
            {"content": "got steered"},
        ])

    (ws / "a.txt").write_text("alpha")
    srv, runtime, thread = _start_server(
        paths, _scripted_maker(paths, steer_script),
    )
    try:
        conn = Connection(paths, source="cli")
        att_s = conn.upload_attachment("steer_note.txt", b"mid-turn info")
        ack = conn.send("first", workspace=str(ws), model="scripted")
        sid = ack["session"]
        assert steer_ready.wait(5)
        s_ack = conn.send(
            "take this too", session=sid, when_busy="steer",
            attachments=[att_s["attachment_id"]],
        )
        assert s_ack["handled_as"] == "steered"
        steer_release.set()
        assert runtime.wait(timeout=10)
        records = Log(paths.sessions / f"{sid}.jsonl").branch()
        steered = [
            r for r in records
            if r.entry.type == "chat/user_message" and r.entry.get("steer")
        ]
        assert len(steered) == 1
        assert (
            steered[0].entry.entries[0].get("attachment_id")
            == att_s["attachment_id"]
        )
    finally:
        _stop_server(srv, thread)

    # 2. Ask reply with attachment preserves attachments/file on sessions/answer.
    srv2, runtime2, thread2 = _start_server(
        paths,
        _scripted_maker(paths, [
            {"tools": [("ask", {"question": "Attach file?"})]},
            {"content": "thanks for attachment"},
        ]),
    )
    try:
        conn2 = Connection(paths, source="cli")
        ack2 = conn2.send("need ask", workspace=str(ws), model="scripted")
        sid2 = ack2["session"]
        assert runtime2.wait(timeout=10)
        ask = runtime2.store.open_ask(sid2)
        assert ask is not None
        att_a = conn2.upload_attachment("answer.txt", b"answer payload")
        r_ack = conn2.send(
            "here it is", session=sid2, reply_to=ask["id"],
            attachments=[att_a["attachment_id"]],
        )
        assert r_ack["handled_as"] == "reply"
        assert runtime2.wait(timeout=10)
        records2 = Log(paths.sessions / f"{sid2}.jsonl").branch()
        answers = [r for r in records2 if r.entry.type == "sessions/answer"]
        assert len(answers) == 1
        assert (
            answers[0].entry.entries[0].get("attachment_id")
            == att_a["attachment_id"]
        )
    finally:
        _stop_server(srv2, thread2)

    # 3. Harness-build crash fallback preserves attachments/file on logged user entry.
    def broken_maker(sid, info, log=None, ask=None):
        raise RuntimeError("boom during harness build")

    srv3, runtime3, thread3 = _start_server(paths, broken_maker)
    try:
        conn3 = Connection(paths, source="cli")
        att_c = conn3.upload_attachment("crash.txt", b"crash payload")
        ack3 = conn3.send(
            "will crash", workspace=str(ws), model="scripted",
            attachments=[att_c["attachment_id"]],
        )
        sid3 = ack3["session"]
        assert runtime3.wait(timeout=10)
        records3 = Log(paths.sessions / f"{sid3}.jsonl").branch()
        user3 = next(r for r in records3 if r.entry.type == "chat/user_message")
        assert user3.entry.entries[0].get("attachment_id") == att_c["attachment_id"]
    finally:
        _stop_server(srv3, thread3)


def test_bwrap_mounts_session_attachments_read_only_and_hides_blobs(env, tmp_path):
    """Real bwrap mount check: hardlinked session attachments are readable
    read-only while ZERO's home and blobs directory remain hidden."""
    import subprocess

    paths, ws = env
    store = AttachmentStore(paths.state / "attachments")
    store.ensure_dirs()
    src = tmp_path / "doc.txt"
    src.write_text("sandbox-visible-payload")
    srv_rt = build_runtime(paths, model="scripted")
    try:
        meta = store.add_host_file(
            srv_rt.store, src, owner_key="local",
        )
        sid = "20261124-090000-deadbeef"
        link_name = safe_link_name("deadbeef", "doc.txt")
        linked = store.materialize_session_link(sid, meta["sha256"], link_name)
        assert linked is not None and linked.is_file()
        att_dir = store.session_dir(sid)
        blob = store.blob_path(meta["sha256"])

        box = sandbox_mod.Sandbox(
            ws,
            private=(paths.home,),
            shown=(att_dir,),
            own_attachments=att_dir,
        )
        # Can read the hardlinked attachment inside bwrap.
        read_cmd = linux.command(box.prepare(["/bin/cat", str(linked)]))
        res_read = subprocess.run(
            read_cmd, env=box.env(), capture_output=True, text=True, timeout=15,
        )
        assert res_read.returncode == 0
        assert res_read.stdout == "sandbox-visible-payload"

        # Cannot write into the session attachments mount inside bwrap.
        write_cmd = linux.command(box.prepare(["/bin/touch", str(att_dir / "escape.txt")]))
        res_write = subprocess.run(
            write_cmd, env=box.env(), capture_output=True, text=True, timeout=15,
        )
        assert res_write.returncode != 0
        assert not (att_dir / "escape.txt").exists()

        # Cannot see the underlying blobs directory under hidden ZERO_HOME.
        blob_cmd = linux.command(box.prepare(["/bin/cat", str(blob)]))
        res_blob = subprocess.run(
            blob_cmd, env=box.env(), capture_output=True, text=True, timeout=15,
        )
        assert res_blob.returncode != 0
    finally:
        srv_rt.store.close()


def test_concurrent_finalize_and_abort_never_poison_blob_on_314t(env):
    """Under free-threaded 3.14t, racing finalize vs abort or duplicate finalize
    must never recreate an unlinked temp file or publish 0 bytes under a
    non-empty digest."""
    import hashlib

    paths, _ = env
    srv_rt = build_runtime(paths, model="scripted")
    try:
        store = AttachmentStore(paths.state / "attachments")
        store.ensure_dirs()
        for trial in range(12):
            body = f"payload-{trial}-".encode() * 400
            digest = hashlib.sha256(body).hexdigest()
            first = store.upload_chunk(
                srv_rt.store,
                owner_key="local",
                name=f"race-{trial}.bin",
                data_bytes=body,
                offset=0,
                final=False,
            )
            uid = first["upload_id"]
            barrier = threading.Barrier(2)
            outcomes = []

            def do_finalize():
                barrier.wait()
                try:
                    res = store.upload_chunk(
                        srv_rt.store,
                        owner_key="local",
                        upload_id=uid,
                        data_bytes=b"",
                        offset=len(body),
                        final=True,
                    )
                    outcomes.append(("finalized", res))
                except Exception as exc:
                    outcomes.append(("error", type(exc).__name__))

            def do_rival():
                barrier.wait()
                try:
                    if trial % 2 == 0:
                        res = store.upload_chunk(
                            srv_rt.store,
                            owner_key="local",
                            upload_id=uid,
                            data_bytes=b"",
                            abort=True,
                        )
                        outcomes.append(("aborted", res))
                    else:
                        res = store.upload_chunk(
                            srv_rt.store,
                            owner_key="local",
                            upload_id=uid,
                            data_bytes=b"",
                            offset=len(body),
                            final=True,
                        )
                        outcomes.append(("finalized", res))
                except Exception as exc:
                    outcomes.append(("error", type(exc).__name__))

            t1 = threading.Thread(target=do_finalize)
            t2 = threading.Thread(target=do_rival)
            t1.start()
            t2.start()
            t1.join(10)
            t2.join(10)
            finalized = [o for o in outcomes if o[0] == "finalized"]
            assert len(finalized) <= 1
            if finalized:
                blob = store.blob_path(digest)
                assert blob.read_bytes() == body
                rows = srv_rt.store.query(
                    "SELECT * FROM attachments WHERE sha256 = ?", digest,
                )
                assert len(rows) == 1
    finally:
        srv_rt.store.close()
