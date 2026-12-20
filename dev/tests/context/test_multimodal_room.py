"""Prepared-request media accounting, bytes_a_token isolation, and compaction."""

import base64
import hashlib
import json

import assembly
import paths
from components.attachments.entries import make_attachment_entry
from components.context import compaction, room
from components.model import ModalitySupport, ModelCapabilities, servers
from components.model.apis import multimodal, responses
from components.model.apis.conversation import AttachmentDescriptor, project_entries
from core import entries, replay
from dev.evalkit.scripted import ScriptedModel
from helpers import entry_records
from sessions.log import Log

PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + b"\x01" * 32
VISION_CAPS = ModelCapabilities(
    input=ModalitySupport(text=True, image=True, audio=True, video=True, pdf=True),
    output=ModalitySupport(text=True),
    reasoning=True,
    tool_calling=True,
)


def test_media_accounting_uses_modality_bounds_never_raw_bytes():
    # Two images with identical 512x512 dimensions but 1000x different raw byte
    # sizes produce the exact same token bound (no bytes/4 fiction!).
    small_file = AttachmentDescriptor(
        attachment_id="a1", name="a.png", media_type="image/png",
        size_bytes=5_000, width=512, height=512,
    )
    huge_file = AttachmentDescriptor(
        attachment_id="a2", name="b.png", media_type="image/png",
        size_bytes=5_000_000, width=512, height=512,
    )
    e1 = multimodal.estimate_attachment_tokens(small_file, "responses")
    e2 = multimodal.estimate_attachment_tokens(huge_file, "responses")
    assert e1.tokens == e2.tokens == 255
    assert e1.method == "image_tiling"
    assert "512px" in e1.uncertainty

    # Google tiling differs from OpenAI tiling by adapter.
    eg = multimodal.estimate_attachment_tokens(small_file, "google_interactions")
    assert eg.tokens == 258
    assert eg.method == "image_tiling"

    # Audio & video account by validated duration_seconds.
    audio = AttachmentDescriptor(
        attachment_id="au1", name="clip.wav", media_type="audio/wav",
        size_bytes=9_000_000, duration_seconds=10.0,
    )
    ea = multimodal.estimate_attachment_tokens(audio, "google_interactions")
    assert ea.tokens == 320 and ea.method == "audio_duration"

    video = AttachmentDescriptor(
        attachment_id="v1", name="clip.mp4", media_type="video/mp4",
        size_bytes=50_000_000, duration_seconds=4.0,
    )
    ev = multimodal.estimate_attachment_tokens(video, "google_interactions")
    assert ev.tokens == 1200 and ev.method == "video_duration"

    # PDF accounts by validated pages with explicit uncertainty.
    pdf = AttachmentDescriptor(
        attachment_id="p1", name="doc.pdf", media_type="application/pdf",
        size_bytes=12_000_000, pages=3,
    )
    ep = multimodal.estimate_attachment_tokens(pdf, "responses")
    assert ep.tokens == 6000 and ep.method == "pdf_pages" and ep.uncertain_local

    # Missing validated metadata returns unbounded (None), never bytes/4.
    unbounded = AttachmentDescriptor(
        attachment_id="u1", name="raw.png", media_type="image/png",
        size_bytes=400_000,
    )
    eu = multimodal.estimate_attachment_tokens(unbounded, "responses")
    assert eu.tokens is None and eu.method == "unbounded"


def test_context_room_withholding_prioritizes_newest_attachment(tmp_path):
    p1 = tmp_path / "old.png"
    p2 = tmp_path / "new.png"
    p1.write_bytes(PNG_BYTES)
    p2.write_bytes(PNG_BYTES + b"new")
    old_att = make_attachment_entry(
        "att_old", name="old.png", media_type="image/png",
        size_bytes=len(PNG_BYTES),
        sha256=hashlib.sha256(PNG_BYTES).hexdigest(),
        path=str(p1),
        metadata={"width": 512, "height": 512},
    )
    new_att = make_attachment_entry(
        "att_new", name="new.png", media_type="image/png",
        size_bytes=len(PNG_BYTES) + 3,
        sha256=hashlib.sha256(PNG_BYTES + b"new").hexdigest(),
        path=str(p2),
        metadata={"width": 512, "height": 512},
    )
    conv = (
        entries.root("system_prompt", "system", text="Sys."),
        entries.make(
            "user_message", id="u1", origin="user",
            fields={"text": "First"}, entries=(old_att,),
        ),
        entries.make(
            "assistant_reply", id="a1", origin="model",
            entries=(entries.make("text", fields={"text": "Got first."}),),
        ),
        entries.make(
            "user_message", id="u2", origin="user",
            fields={"text": "Second"}, entries=(new_att,),
        ),
    )
    # Budget 300 tokens fits ONE 255-token image, not two (510 tokens).
    prepared = responses.prepare_request(
        "prism", conv, capabilities=VISION_CAPS, media_budget=300,
    )
    assert prepared.native_media_count == 1
    assert prepared.media_tokens == 255
    # Newest attachment delivered natively; older withheld with factual note.
    assert isinstance(prepared.body["input"][0]["content"], str)
    assert "exceeds remaining context room" in prepared.body["input"][0]["content"]
    assert isinstance(prepared.body["input"][2]["content"], list)
    assert any(
        part["type"] == "input_image"
        for part in prepared.body["input"][2]["content"]
    )


def test_bytes_a_token_excludes_native_media_step_pairs(tmp_path):
    img = tmp_path / "frame.png"
    img.write_bytes(PNG_BYTES)
    att = make_attachment_entry(
        "att_m1", name="frame.png", media_type="image/png",
        size_bytes=len(PNG_BYTES),
        sha256=hashlib.sha256(PNG_BYTES).hexdigest(),
        path=str(img),
        metadata={"width": 512, "height": 512},
    )
    # Step 1->2 has a tool result with an inline image (2000B text + image jumped
    # prompt_tokens by 10,000, which would corrupt text bytes/token to 1.0!).
    # Step 2->3 is pure text (4000B text -> +1000 prompt tokens = ~4.0 B/tok).
    recs = entry_records([
        {"type": "assistant", "prompt_tokens": 1_000,
         "message": {"role": "assistant", "content": "s0"}},
        {"type": "tool", "call": "c0", "result": "x" * 2_000,
         "entries": (att,)},
        {"type": "assistant", "prompt_tokens": 11_000,
         "native_media_count": 1,
         "input_tokens_by_modality": {"text": 1_500, "image": 9_500},
         "message": {"role": "assistant", "content": "s1"}},
        {"type": "tool", "call": "c1", "result": "y" * 4_000},
        {"type": "assistant", "prompt_tokens": 12_000,
         "native_media_count": 1,
         "input_tokens_by_modality": {"text": 2_500, "image": 9_500},
         "message": {"role": "assistant", "content": "s2"}},
    ])
    ratio = room.bytes_a_token(recs)
    # Clean step (s1 -> s2) calibrates around 4.0 bytes/token, NOT poisoned to 1.0!
    assert ratio is not None
    assert ratio > 3.5

    # If ONLY contaminated media pairs exist, bytes_a_token returns None.
    only_media = entry_records([
        {"type": "assistant", "prompt_tokens": 1_000,
         "message": {"role": "assistant", "content": "s0"}},
        {"type": "tool", "call": "c0", "result": "x" * 2_000,
         "entries": (att,)},
        {"type": "assistant", "prompt_tokens": 5_000,
         "native_media_count": 1,
         "message": {"role": "assistant", "content": "s1"}},
    ])
    assert room.bytes_a_token(only_media) is None


def test_instruction_budget_excludes_generated_file_lists():
    for reason in compaction.OCCASIONS:
        text = compaction.handoff_instructions(reason, keeps_answer=True)
        assert "## Attachments" not in text and "## Saved outputs" not in text
        assert room.tokens(text) <= compaction.instruction_tokens()


def test_compaction_preserves_attachments_across_ordinary_cleared_only_and_fresh(
    tmp_path,
):
    img_user = tmp_path / "user_photo.png"
    img_tool = tmp_path / "tool_render.png"
    img_user.write_bytes(PNG_BYTES)
    img_tool.write_bytes(PNG_BYTES + b"tool")
    att_u = make_attachment_entry(
        "att_user1", name="user_photo.png", media_type="image/png",
        size_bytes=len(PNG_BYTES),
        sha256=hashlib.sha256(PNG_BYTES).hexdigest(),
        path=str(img_user),
        metadata={"width": 512, "height": 512},
    )
    att_t = make_attachment_entry(
        "att_tool1", name="tool_render.png", media_type="image/png",
        size_bytes=len(PNG_BYTES) + 4,
        sha256=hashlib.sha256(PNG_BYTES + b"tool").hexdigest(),
        path=str(img_tool),
        metadata={"width": 1024, "height": 1024},
    )

    paths.models_file().write_text(
        '[vis]\nurl = "http://localhost:8009/v1"\napi = "chat_completions"\n'
        'context_window = 65536\n'
        'capabilities = { input = { text = true, image = true }, '
        'output = { text = true }, tool_calling = true }\n'
    )
    servers.CACHE.clear()
    from core import tools as core_tools

    from core.prompts import Prompts

    @core_tools.tool(
        Prompts("# Tools\n## fixture_emit_image\nEmit a fixture image."),
        metadata={"permissions": {"needs_permission": lambda args: False}},
    )
    def fixture_emit_image():
        # Short text (<= CLEAR_FROM_TOKENS) plus large inline image attachment.
        return core_tools.Result("Rendered.", entries=(att_t,))

    old_tool = core_tools.TOOLS.get("fixture_emit_image")
    core_tools.TOOLS["fixture_emit_image"] = fixture_emit_image.declared
    try:
        client = ScriptedModel([
            {"tools": [("fixture_emit_image", {})]},
            {"content": "Got the render."},
            {"content": "Turn 2 reply."},
            # Handoff call intentionally OMITS ## Attachments to verify
            # deterministic code-owned preservation!
            {"content": "## The user's requests\n- Checked image.\n\n## Next\n- Done."},
            # Fresh compaction model-written handoff also omits ## Attachments.
            {"content": "## Done\n- Round 1 finished."},
        ])
        session = assembly.make_session(
            "vis/v1",
            tmp_path / "logs",
            client=client,
            mode="full",
            workspace=tmp_path / "ws",
            limits={"model_retry_seconds": 0},
        )
        t1 = session.open_turn("Check photo", carried={"entries": (att_u,)})
        assert session.run(t1) == "answered"
        # Make Turn 2 exceed the 20% tail share at line=60_000 (12_000 tokens)
        # so Turn 1's tool-result image sits before `start` and is cleared.
        assert session.run_turn("Any more notes? " + ("z" * 13_000)) == "answered"

        # 1. Clearing-only compaction clears the short-text tool result's stale
        #    inline image (downgrading delivery="reference") AND carries active
        #    attachment IDs structurally.
        rec_clear = compaction.compact(
            session, "line", 60_000, tmp_path / "results",
            limits=session.tool_context["limits"],
        )
        assert rec_clear.entry.get("cleared_only") is True
        saved_atts = rec_clear.entry.get("attachments")
        assert {a["attachment_id"] for a in saved_atts} == {
            "att_user1", "att_tool1",
        }
        # In replayed context, the cleared tool result's attachment is now
        # delivery="reference" (no longer re-sent natively as base64!).
        replayed_tool = next(
            e for e in session.entries if entries.has(e, "tool_result")
        )
        assert replayed_tool.entries[0].get("delivery") == "reference"
        wire_after_clear = responses.request(
            "m", session.entries, capabilities=VISION_CAPS,
        )
        [fco] = [
            item for item in wire_after_clear["input"]
            if item["type"] == "function_call_output"
        ]
        assert isinstance(fco["output"], str)
        assert base64.b64encode(PNG_BYTES + b"tool").decode() not in fco["output"]
        # Original log record on disk remains untouched ("inline").
        orig_tool = next(
            r.entry for r in Log(session.log.path).branch()
            if entries.has(r.entry, "tool_result")
        )
        assert orig_tool.entries[0].get("delivery") == "inline"

        # 2. Ordinary compaction deterministically appends authoritative
        #    ## Attachments even though the model handoff omitted it!
        rec_ord = compaction.compact(
            session, "user", 60_000, tmp_path / "results",
            limits=session.tool_context["limits"],
        )
        assert not rec_ord.entry.get("cleared_only")
        ord_summary = replay.boundary_summary(rec_ord.entry)
        assert "## Attachments" in ord_summary
        assert "att_user1: user_photo.png (image/png)" in ord_summary
        assert "att_tool1: tool_render.png (image/png)" in ord_summary
        assert {a["attachment_id"] for a in rec_ord.entry.get("attachments")} == {
            "att_user1", "att_tool1",
        }

        # 3. Fresh compaction (model-written AND caller-provided) carries forward
        #    authoritative attachment IDs from the previous compaction boundary!
        rec_fresh_model = compaction.fresh(
            session, None, 60_000, limits=session.tool_context["limits"],
            reason="round", occasion="round 1 ended",
        )
        fm_summary = replay.boundary_summary(rec_fresh_model.entry)
        assert "## Attachments" in fm_summary
        assert "att_user1" in fm_summary and "att_tool1" in fm_summary
        assert {
            a["attachment_id"] for a in rec_fresh_model.entry.get("attachments")
        } == {"att_user1", "att_tool1"}

        rec_fresh_caller = compaction.fresh(
            session, "Caller summary only.", 60_000,
            limits=session.tool_context["limits"],
            reason="round", occasion="round 2 ended",
        )
        fc_summary = replay.boundary_summary(rec_fresh_caller.entry)
        assert "## Attachments" in fc_summary
        assert "att_user1" in fc_summary and "att_tool1" in fc_summary

        # Trailing bare "## Attachments" without a trailing newline is replaced
        # cleanly rather than duplicated.
        replaced = compaction.with_references(
            "## Next\n- Continue.\n\n## Attachments",
            [{"attachment_id": "att_user1", "name": "user_photo.png",
              "media_type": "image/png", "path": str(img_user)}],
        )
        assert replaced.count("## Attachments") == 1
        assert "att_user1: user_photo.png" in replaced
    finally:
        if old_tool is None:
            core_tools.TOOLS.pop("fixture_emit_image", None)
        else:
            core_tools.TOOLS["fixture_emit_image"] = old_tool


def test_multiturn_media_accounting_avoids_double_counting_and_stale_prefix_overflow(
    tmp_path,
):
    pdf_a = tmp_path / "a.pdf"
    pdf_b = tmp_path / "b.pdf"
    pdf_a.write_bytes(b"%PDF-1.4 A" + b"a" * 200)
    pdf_b.write_bytes(b"%PDF-1.4 B" + b"b" * 200)
    # 14-page PDF = 28,000 tokens; window=54,000 gives input_room ~50,700
    # (fits ONE 28,000-token PDF even on Turn 1 uncounted, NOT two = 56,000).
    att_a = make_attachment_entry(
        "att_pdf_a", name="a.pdf", media_type="application/pdf",
        size_bytes=pdf_a.stat().st_size,
        sha256=hashlib.sha256(pdf_a.read_bytes()).hexdigest(),
        path=str(pdf_a),
        metadata={"pages": 14},
    )
    att_b = make_attachment_entry(
        "att_pdf_b", name="b.pdf", media_type="application/pdf",
        size_bytes=pdf_b.stat().st_size,
        sha256=hashlib.sha256(pdf_b.read_bytes()).hexdigest(),
        path=str(pdf_b),
        metadata={"pages": 14},
    )
    paths.models_file().write_text(
        '[bounded_pdf]\n'
        'url = "http://localhost:8015/v1"\n'
        'api = "chat_completions"\n'
        'context_window = 54000\n'
        'capabilities = { input = { text = true, pdf = true }, '
        'output = { text = true }, tool_calling = true }\n'
    )
    servers.CACHE.clear()
    # 1. Double-counting regression:
    # Turn 1 reports prompt_tokens=32_000 (4_000 text + 28_000 PDF A).
    # Turn 2 adds small text -> PDF A MUST remain native (not double-counted!).
    client = ScriptedModel([
        {"content": "Got A.", "prompt_tokens": 32_000, "completion_tokens": 10},
        {"content": "Still see A.", "prompt_tokens": 32_040,
         "completion_tokens": 10},
    ])
    session = assembly.make_session(
        "bounded_pdf/m1",
        tmp_path / "logs",
        client=client,
        mode="full",
        workspace=tmp_path / "ws",
        limits={"model_retry_seconds": 0, "reply_room_tokens": 1000,
                "handoff_room_tokens": 1000},
    )
    session.model.server.request_context_window = 54_000

    t1 = session.open_turn("Read A.", carried={"entries": (att_a,)})
    assert session.run(t1) == "answered"
    assert any(
        isinstance(m.get("content"), list)
        and any(p.get("type") == "file" for p in m["content"])
        for m in client.calls[0]
    )
    reply1 = next(
        r.entry for r in Log(session.log.path).branch()
        if entries.has(r.entry, "assistant_reply")
    )
    assert reply1.get("native_media_tokens") == 28_000

    # Turn 2: small text follow-up must keep PDF A native (not double-counted).
    assert session.run_turn("Any footnotes?") == "answered"
    turn2_user1 = client.calls[1][1]
    assert isinstance(turn2_user1["content"], list)
    assert any(p.get("type") == "file" for p in turn2_user1["content"])

    # 2. Stale last.prompt_tokens overflow regression:
    #    Turn 1 sent PDF A (28k tok, prompt_tokens=32k, native_media_tokens=28k).
    #    Appending Turn 2 with PDF B (28,000 tok) under a 54,000 bounded window:
    #    newest-first keeps B native and withholds A, and before_model_request +
    #    room.measure subtract prior media instead of raising ModelLimitExceeded!
    from core.records import Step, Turn
    session.write("user", text="Now read B.", entries=(att_b,))
    ctx_hook = next(
        h for h in session.hooks.hooks if type(h).__name__ == "Context"
    )
    step = Step(Turn(session, "Now read B."), 2)
    stop = ctx_hook.before_model_request(
        step, session.entries, session.tool_schemas(),
    )
    assert stop is None
    assert step.prepared_request is not None
    assert step.prepared_request.media_tokens == 28_000
    measured = room.measure(
        session.log.branch(), session.entries, session.tool_schemas(),
        prepared=step.prepared_request,
    )
    assert measured.tokens < 54_000
    msgs = step.prepared_request.body["messages"]
    file_names = [
        p["file"]["filename"]
        for m in msgs
        if isinstance(m.get("content"), list)
        for p in m["content"]
        if p.get("type") == "file"
    ]
    assert file_names == ["b.pdf"]
    assert any(
        isinstance(m.get("content"), str)
        and "exceeds remaining context room" in m["content"]
        for m in msgs
    )


def test_turn2_over_window_and_unsupported_pdf_withhold_without_failing(tmp_path):
    big_pdf = tmp_path / "huge.pdf"
    big_pdf.write_bytes(b"%PDF-1.4 HUGE" + b"h" * 500)
    # 40 pages = 80,000 tokens (exceeds a 32,768 bounded vision/PDF window).
    att_40 = make_attachment_entry(
        "att_big40", name="huge.pdf", media_type="application/pdf",
        size_bytes=big_pdf.stat().st_size,
        sha256=hashlib.sha256(big_pdf.read_bytes()).hexdigest(),
        path=str(big_pdf),
        metadata={"pages": 40},
    )
    # 600 pages = 1,200,000 tokens on a text-only model (pdf = false).
    att_600 = make_attachment_entry(
        "att_big600", name="huge.pdf", media_type="application/pdf",
        size_bytes=big_pdf.stat().st_size,
        sha256=hashlib.sha256(big_pdf.read_bytes()).hexdigest(),
        path=str(big_pdf),
        metadata={"pages": 600},
    )
    paths.models_file().write_text(
        '[vis_32k]\n'
        'url = "http://localhost:8016/v1"\n'
        'api = "chat_completions"\n'
        'context_window = 32768\n'
        'capabilities = { input = { text = true, pdf = true }, '
        'output = { text = true }, tool_calling = true }\n'
        '[text_only]\n'
        'url = "http://localhost:8017/v1"\n'
        'api = "chat_completions"\n'
        'context_window = 32768\n'
        'capabilities = { input = { text = true, pdf = false }, '
        'output = { text = true }, tool_calling = true }\n'
    )
    servers.CACHE.clear()

    # 1. Bounded vision/PDF model on Turn 2+ with an over-window 40-page PDF.
    c_vis = ScriptedModel([
        {"content": "Ready.", "prompt_tokens": 400, "completion_tokens": 5},
        {"content": "Handled via ref.", "prompt_tokens": 480,
         "completion_tokens": 5},
    ])
    s_vis = assembly.make_session(
        "vis_32k/m1", tmp_path / "logs_vis", client=c_vis,
        mode="full", workspace=tmp_path / "ws",
        limits={"model_retry_seconds": 0},
    )
    s_vis.model.server.request_context_window = 32_768
    assert s_vis.run_turn("Hello.") == "answered"
    t2_vis = s_vis.open_turn("Inspect huge.", carried={"entries": (att_40,)})
    assert s_vis.run(t2_vis) == "answered"
    assert isinstance(c_vis.calls[1][-1]["content"], str)
    assert "exceeds remaining context room" in c_vis.calls[1][-1]["content"]
    assert not any(
        entries.has(r.entry, "compaction_handoff")
        for r in Log(s_vis.log.path).branch()
    )

    # 2. Bounded text-only model on Turn 2+ with a 600-page PDF -> no false
    #    compaction, no ModelLimitExceeded, cleanly withheld!
    c_txt = ScriptedModel([
        {"content": "Ready.", "prompt_tokens": 400, "completion_tokens": 5},
        {"content": "Text only.", "prompt_tokens": 480, "completion_tokens": 5},
    ])
    s_txt = assembly.make_session(
        "text_only/m1", tmp_path / "logs_txt", client=c_txt,
        mode="full", workspace=tmp_path / "ws",
        limits={"model_retry_seconds": 0},
    )
    s_txt.model.server.request_context_window = 32_768
    assert s_txt.run_turn("Hello.") == "answered"
    t2_txt = s_txt.open_turn("Inspect huge.", carried={"entries": (att_600,)})
    assert s_txt.run(t2_txt) == "answered"
    assert isinstance(c_txt.calls[1][-1]["content"], str)
    assert "does not support pdf input" in c_txt.calls[1][-1]["content"]
    assert not any(
        entries.has(r.entry, "compaction_handoff")
        for r in Log(s_txt.log.path).branch()
    )


def test_compaction_handoff_call_bounds_inline_media(tmp_path):
    huge_pdf = tmp_path / "manual.pdf"
    huge_pdf.write_bytes(b"%PDF-1.4 MANUAL" + b"m" * 300)
    # 25 pages = 50,000 tokens -> exceeds a 40,000-window handoff budget.
    att_25 = make_attachment_entry(
        "att_manual", name="manual.pdf", media_type="application/pdf",
        size_bytes=huge_pdf.stat().st_size,
        sha256=hashlib.sha256(huge_pdf.read_bytes()).hexdigest(),
        path=str(huge_pdf),
        metadata={"pages": 25},
    )
    paths.models_file().write_text(
        '[small_pdf]\n'
        'url = "http://localhost:8018/v1"\n'
        'api = "chat_completions"\n'
        'context_window = 40000\n'
        'capabilities = { input = { text = true, pdf = true }, '
        'output = { text = true }, tool_calling = true }\n'
    )
    servers.CACHE.clear()
    client = ScriptedModel([
        {"content": "Turn 1 done.", "prompt_tokens": 500, "completion_tokens": 5},
        {"content": "Turn 2 done.", "prompt_tokens": 600, "completion_tokens": 5},
        {"content": "## Next\n- Continue."},
    ])
    session = assembly.make_session(
        "small_pdf/m1", tmp_path / "logs_h", client=client,
        mode="full", workspace=tmp_path / "ws",
        limits={"model_retry_seconds": 0, "handoff_room_tokens": 1000},
    )
    session.model.server.request_context_window = 40_000
    t1 = session.open_turn("Check manual.", carried={"entries": (att_25,)})
    assert session.run(t1) == "answered"
    assert session.run_turn("Next step.") == "answered"

    rec = compaction.compact(
        session, "user", 40_000, tmp_path / "results",
        limits=session.tool_context["limits"],
    )
    assert rec is not None
    handoff_msgs = client.calls[2]
    # Handoff call bounded media so the 25-page PDF was NOT sent inline!
    assert not any(
        isinstance(m.get("content"), list)
        and any(p.get("type") == "file" for p in m["content"])
        for m in handoff_msgs
    )
