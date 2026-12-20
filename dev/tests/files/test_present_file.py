"""Tests for present_file: reference-only cards, soft caps, ask/decline fallback."""

from types import SimpleNamespace

from PIL import Image

from components.attachments.service import AttachmentsService, SessionAttachments
from components.attachments.store import SCHEMA as ATT_SCHEMA
from components.files import tool as files_tool
from components.model import ModalitySupport, ModelCapabilities
from components.model.apis.conversation import ProjectionCache
from components.model.apis.multimodal import plan_delivery
from components.sandbox.sandbox import Sandbox
from core.entries import Entry
from server.store import Store


def _session_attachments(tmp_path, *, max_file_mb=100, max_store_mb=4096):
    home = tmp_path / "home"
    state = home / "state"
    db = Store(state / "state.sqlite", schemas=(ATT_SCHEMA,))
    runtime = SimpleNamespace(
        store=db,
        paths=SimpleNamespace(state=state, sessions=state / "sessions"),
        config=lambda: {
            "max_attachment_megabytes": max_file_mb,
            "max_attachment_store_megabytes": max_store_mb,
        },
    )
    svc = AttachmentsService()
    svc.attach(runtime)
    svc.begin()
    return SessionAttachments(svc, "sess1"), svc, db


def test_present_file_snapshots_as_reference_never_promoted_to_native_media(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    img_path = ws / "chart.png"
    Image.new("RGB", (64, 48), (20, 80, 180)).save(img_path, format="PNG")
    box = Sandbox(ws)
    sess_att, _, _ = _session_attachments(tmp_path)

    res = files_tool.present_file(
        path="chart.png",
        title="Final Chart",
        sandbox=box,
        session_attachments=sess_att,
    )
    assert not res.failed
    assert res.fields["delivery"] == "reference"
    assert res.fields["snapshotted"] is True
    assert res.fields["attachment_id"].startswith("att_")
    assert len(res.entries) == 1
    att_entry = res.entries[0]
    assert att_entry.type == "attachments/file"
    assert att_entry.get("delivery") == "reference"

    # Even with a full vision model, delivery="reference" is NEVER promoted to native.
    tool_res_entry = Entry(
        "tools/result",
        origin="tool",
        fields={"call_id": "c1", "name": "present_file", "text": res.text},
        entries=(att_entry,),
    )
    cache = ProjectionCache()
    projections = cache.project([tool_res_entry])
    caps = ModelCapabilities(
        input=ModalitySupport(text=True, image=True, audio=True, video=True, pdf=True),
        output=ModalitySupport(text=True),
    )
    plan = plan_delivery(
        [tool_res_entry], projections, api_name="responses", capabilities=caps,
    )
    assert plan.native_count == 0
    assert all(dec.outcome == "reference" for dec in plan.estimates)


def test_present_file_over_soft_cap_asks_and_handles_approve_vs_decline(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    big = ws / "big.bin"
    # 2 MiB file with 1 MiB soft cap.
    big.write_bytes(b"A" * (2 * 1024 * 1024))
    box = Sandbox(ws)
    sess_att, svc, db = _session_attachments(tmp_path, max_file_mb=1, max_store_mb=4096)
    limits = {"max_attachment_megabytes": 1, "max_attachment_store_megabytes": 4096}

    # Declined: does NOT snapshot into store; references workspace path in place.
    asks = []

    def decline(_call, why):
        asks.append(why)
        return False

    declined = files_tool.present_file(
        path="big.bin",
        sandbox=box,
        limits=limits,
        session_attachments=sess_att,
        present_file_ask=decline,
    )
    assert not declined.failed
    assert len(asks) == 1
    assert declined.fields["delivery"] == "reference"
    assert declined.fields["snapshotted"] is False
    assert "attachment_id" not in declined.fields
    assert declined.fields["path"] == str(big.resolve())
    assert declined.entries[0].get("delivery") == "reference"
    assert declined.entries[0].get("attachment_id") == ""
    assert svc.store.stored_blob_bytes(db) == 0

    # Approved: snapshots into attachment store with delivery="reference".
    approved = files_tool.present_file(
        path="big.bin",
        sandbox=box,
        limits=limits,
        session_attachments=sess_att,
        present_file_ask=lambda _c, _w: True,
    )
    assert not approved.failed
    assert approved.fields["delivery"] == "reference"
    assert approved.fields["snapshotted"] is True
    assert approved.fields["attachment_id"].startswith("att_")
    assert svc.store.stored_blob_bytes(db) == 2 * 1024 * 1024


def test_present_file_zero_cap_is_unlimited_and_existing_attachment_no_copy(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    big = ws / "data.txt"
    big.write_bytes(b"Z" * (2 * 1024 * 1024))
    box = Sandbox(ws)
    sess_att, svc, db = _session_attachments(tmp_path, max_file_mb=0, max_store_mb=0)
    limits = {"max_attachment_megabytes": 0, "max_attachment_store_megabytes": 0}
    asked = []
    res = files_tool.present_file(
        path="data.txt",
        sandbox=box,
        limits=limits,
        session_attachments=sess_att,
        present_file_ask=lambda *a: asked.append(a) or False,
    )
    assert not res.failed
    assert asked == []
    assert res.fields["snapshotted"] is True
    aid = res.fields["attachment_id"]

    # Presenting an existing attachment_id reuses it with delivery="reference".
    again = files_tool.present_file(
        attachment_id=aid,
        title="Reusable Data",
        sandbox=box,
        session_attachments=sess_att,
    )
    assert not again.failed
    assert again.fields["attachment_id"] == aid
    assert again.fields["delivery"] == "reference"
    assert again.entries[0].get("name") == "Reusable Data"
    assert svc.store.stored_blob_bytes(db) == 2 * 1024 * 1024


def test_present_file_refuses_hidden_sandbox_path(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    secret_dir = tmp_path / "hidden-zero"
    secret_dir.mkdir()
    secret = secret_dir / "keys.toml"
    secret.write_text("SECRET=1\n")
    box = Sandbox(ws, private=[secret_dir])
    res = files_tool.present_file(path=str(secret), sandbox=box)
    assert res.failed is True
    assert "doesn't exist" in res.text


def _make_model_server():
    import paths as home_paths
    from components.model import servers

    home_paths.models_file().write_text(
        '[pf_srv]\n'
        'url = "http://localhost:8019/v1"\n'
        'api = "chat_completions"\n'
        'context_window = 65536\n'
        'capabilities = { input = { text = true }, '
        'output = { text = true }, tool_calling = true }\n'
    )
    servers.CACHE.clear()


def test_present_file_session_park_approve_and_decline(tmp_path):
    import assembly
    from core import entries, timeline
    from core.asking import PARK
    from dev.evalkit.scripted import ScriptedModel
    from sessions.log import Log

    _make_model_server()
    ws = tmp_path / "ws"
    ws.mkdir()
    big = ws / "big.bin"
    big.write_bytes(b"B" * (2 * 1024 * 1024))
    limits = {
        "max_attachment_megabytes": 1,
        "max_attachment_store_megabytes": 4096,
        "model_retry_seconds": 0,
    }

    # 1. ask=PARK + decline -> runs present_file with workspace-path fallback
    #    and finishes the turn (never aborts with "declined").
    sess_att_no, svc_no, db_no = _session_attachments(
        tmp_path / "no", max_file_mb=1, max_store_mb=4096,
    )
    client_no = ScriptedModel([
        {"tools": [("present_file", {"path": "big.bin", "title": "Big File"})]},
        {"content": "Referenced without snapshot."},
    ])
    session_no = assembly.make_session(
        "pf_srv/m1",
        tmp_path / "logs_no",
        client=client_no,
        mode="workspace",
        ask=PARK,
        workspace=ws,
        limits=limits,
    )
    session_no.tool_context["session_attachments"] = sess_att_no
    turn_no = session_no.open_turn("Present big.bin")
    assert session_no.run(turn_no) == "waiting"
    parked_no = timeline.parked_ask(
        Log(session_no.log.path).unfinished_turn(), current_turn=True,
    )
    assert parked_no is not None
    assert parked_no.entry.get("tool") == "present_file"
    assert parked_no.entry.get("choices") == ("yes", "no")

    resumed_no = session_no.reply({
        "ask": parked_no.entry.id,
        "choice": "no",
        "yes": False,
        "text": "",
    })
    assert session_no.run(resumed_no) == "answered"
    [tool_rec_no] = [
        r for r in Log(session_no.log.path).branch()
        if entries.has(r.entry, "tool_result")
    ]
    assert tool_rec_no.entry.get("fields", {}).get("snapshotted") is False
    assert tool_rec_no.entry.get("fields", {}).get("delivery") == "reference"
    assert svc_no.store.stored_blob_bytes(db_no) == 0

    # 2. ask=PARK + approve -> snapshots into attachment store with reference card.
    sess_att_yes, svc_yes, db_yes = _session_attachments(
        tmp_path / "yes", max_file_mb=1, max_store_mb=4096,
    )
    client_yes = ScriptedModel([
        {"tools": [("present_file", {"path": "big.bin", "title": "Big File"})]},
        {"content": "Snapshotted and presented."},
    ])
    session_yes = assembly.make_session(
        "pf_srv/m1",
        tmp_path / "logs_yes",
        client=client_yes,
        mode="workspace",
        ask=PARK,
        workspace=ws,
        limits=limits,
    )
    session_yes.tool_context["session_attachments"] = sess_att_yes
    turn_yes = session_yes.open_turn("Present big.bin")
    assert session_yes.run(turn_yes) == "waiting"
    parked_yes = timeline.parked_ask(
        Log(session_yes.log.path).unfinished_turn(), current_turn=True,
    )
    assert parked_yes is not None
    resumed_yes = session_yes.reply({
        "ask": parked_yes.entry.id,
        "choice": "yes",
        "yes": True,
        "text": "",
    })
    assert session_yes.run(resumed_yes) == "answered"
    [tool_rec_yes] = [
        r for r in Log(session_yes.log.path).branch()
        if entries.has(r.entry, "tool_result")
    ]
    fields_yes = tool_rec_yes.entry.get("fields", {})
    assert fields_yes.get("snapshotted") is True
    assert fields_yes.get("delivery") == "reference"
    assert fields_yes.get("attachment_id", "").startswith("att_")
    assert svc_yes.store.stored_blob_bytes(db_yes) == 2 * 1024 * 1024


def test_present_file_session_modes_interactive_readonly_and_bypass(tmp_path):
    import assembly
    from core import entries
    from dev.evalkit.scripted import ScriptedModel
    from sessions.log import Log

    _make_model_server()
    ws = tmp_path / "ws"
    ws.mkdir()
    big = ws / "big.bin"
    big.write_bytes(b"C" * (2 * 1024 * 1024))
    limits = {
        "max_attachment_megabytes": 1,
        "max_attachment_store_megabytes": 4096,
        "model_retry_seconds": 0,
    }

    # 1. default + interactive callable ask(call, why) gets a real Call object.
    seen_calls = []

    def ask_cb(call, why):
        seen_calls.append((call.name, call.args, why))
        return False

    sess_att_def, svc_def, db_def = _session_attachments(
        tmp_path / "def", max_file_mb=1, max_store_mb=4096,
    )
    s_def = assembly.make_session(
        "pf_srv/m1",
        tmp_path / "logs_def",
        client=ScriptedModel([
            {"tools": [("present_file", {"path": "big.bin"})]},
            {"content": "Done default."},
        ]),
        mode="workspace",
        ask=ask_cb,
        workspace=ws,
        limits=limits,
    )
    s_def.tool_context["session_attachments"] = sess_att_def
    assert s_def.run_turn("Present big.bin") == "answered"
    assert len(seen_calls) == 1
    assert seen_calls[0][0] == "present_file"
    assert seen_calls[0][1]["path"] == "big.bin"
    assert svc_def.store.stored_blob_bytes(db_def) == 0

    # 2. readOnly refuses snapshot silently and falls back to workspace reference.
    sess_att_ro, svc_ro, db_ro = _session_attachments(
        tmp_path / "ro", max_file_mb=1, max_store_mb=4096,
    )
    s_ro = assembly.make_session(
        "pf_srv/m1",
        tmp_path / "logs_ro",
        client=ScriptedModel([
            {"tools": [("present_file", {"path": "big.bin"})]},
            {"content": "Done readOnly."},
        ]),
        mode="readOnly",
        workspace=ws,
        limits=limits,
    )
    s_ro.tool_context["session_attachments"] = sess_att_ro
    assert s_ro.run_turn("Present big.bin") == "answered"
    assert svc_ro.store.stored_blob_bytes(db_ro) == 0

    # 3. full still asks on soft caps (limit asks apply in every
    #    mode): approving snapshots; ask=None falls back cleanly without crash.
    bp_asks = []
    sess_att_bp, svc_bp, db_bp = _session_attachments(
        tmp_path / "bp", max_file_mb=1, max_store_mb=4096,
    )
    s_bp = assembly.make_session(
        "pf_srv/m1",
        tmp_path / "logs_bp",
        client=ScriptedModel([
            {"tools": [("present_file", {"path": "big.bin"})]},
            {"content": "Done bypass approve."},
        ]),
        mode="full",
        ask=lambda call, why: bp_asks.append((call.name, why)) or True,
        workspace=ws,
        limits=limits,
    )
    s_bp.tool_context["session_attachments"] = sess_att_bp
    assert s_bp.run_turn("Present big.bin") == "answered"
    assert len(bp_asks) == 1 and bp_asks[0][0] == "present_file"
    [rec_bp] = [
        r for r in Log(s_bp.log.path).branch()
        if entries.has(r.entry, "tool_result")
    ]
    assert rec_bp.entry.get("fields", {}).get("snapshotted") is True
    assert svc_bp.store.stored_blob_bytes(db_bp) == 2 * 1024 * 1024

    sess_att_bp_none, svc_bp_none, db_bp_none = _session_attachments(
        tmp_path / "bp_none", max_file_mb=1, max_store_mb=4096,
    )
    s_bp_none = assembly.make_session(
        "pf_srv/m1",
        tmp_path / "logs_bp_none",
        client=ScriptedModel([
            {"tools": [("present_file", {"path": "big.bin"})]},
            {"content": "Done bypass fallback."},
        ]),
        mode="full",
        ask=None,
        workspace=ws,
        limits=limits,
    )
    s_bp_none.tool_context["session_attachments"] = sess_att_bp_none
    assert s_bp_none.run_turn("Present big.bin") == "answered"
    assert svc_bp_none.store.stored_blob_bytes(db_bp_none) == 0
