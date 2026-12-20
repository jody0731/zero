"""Offline native multimodal delivery tests across all 3 wire adapters."""

import base64
import hashlib
import json
from pathlib import Path
import time

import pytest

import assembly
import paths
from components.attachments.entries import ATTACHMENT_TYPE, make_attachment_entry
from components.context import room
from components.model import ModalitySupport, ModelCapabilities, servers
from components.model.apis import (
    chat_completions,
    google_interactions,
    multimodal,
    responses,
)
from components.model.apis.conversation import ProjectionCache, project_entries
from core import entries, timeline
from dev.evalkit.scripted import ScriptedModel
from dev.tests.attachments.svg_fixtures import (
    COMMENTED_XML,
    SVG_LICENSE_BYTES,
    WHITESPACE_PADDED_SVG,
    svg_with_license,
)

PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + b"\x01" * 32
WAV_BYTES = b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 32
OGG_BYTES = b"OggS\x00\x02" + b"\x00" * 32
MP4_BYTES = b"\x00\x00\x00\x18ftypisom" + b"\x00" * 32
PDF_BYTES = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\n%%EOF\n"
TXT_BYTES = b"plain notes\n"

ALL_CAPS = ModelCapabilities(
    input=ModalitySupport(
        text=True, image=True, audio=True, video=True, pdf=True,
    ),
    output=ModalitySupport(text=True),
    reasoning=True,
    tool_calling=True,
)
TEXT_ONLY_CAPS = ModelCapabilities(
    input=ModalitySupport(
        text=True, image=False, audio=False, video=False, pdf=False,
    ),
    output=ModalitySupport(text=True),
    reasoning=True,
    tool_calling=True,
)
UNKNOWN_CAPS = ModelCapabilities(
    input=ModalitySupport(text=True),
    output=ModalitySupport(text=True),
    reasoning=True,
    tool_calling=True,
)


def _write_blob(tmp_path, name, data):
    path = tmp_path / name
    path.write_bytes(data)
    return path


def _att(path, *, aid="att_1", media_type, delivery="inline", metadata=None):
    data = path.read_bytes() if path.exists() else b""
    return make_attachment_entry(
        aid,
        name=path.name,
        media_type=media_type,
        size_bytes=len(data),
        sha256=hashlib.sha256(data).hexdigest(),
        path=str(path),
        delivery=delivery,
        metadata=metadata,
    )


def _sys():
    return entries.root("system_prompt", "system", text="System.")


def _user(text, *attachments):
    return entries.make(
        "user_message",
        id="u1",
        origin="user",
        fields={"text": text},
        entries=tuple(attachments) or None,
    )


def _tool_turn(calls_and_results):
    """Build assistant tool_call entry + matched tools/result entries."""
    call_children = []
    result_entries = []
    for cid, tname, output_text, atts in calls_and_results:
        call_children.append(
            entries.make(
                "tool_call",
                id=cid,
                fields={"call_id": cid, "name": tname, "arguments": "{}"},
            ),
        )
        result_entries.append(
            entries.make(
                "tool_result",
                id=f"res_{cid}",
                origin="tool",
                links=(entries.Link("answers", cid),),
                fields={"call": cid, "tool": tname, "result": output_text},
                entries=tuple(atts) or None,
            ),
        )
    assistant = entries.make(
        "assistant_reply",
        id="a1",
        origin="model",
        entries=tuple(call_children),
    )
    return (assistant, *result_entries)


def test_projection_cache_stays_neutral_without_blobs_or_decisions(tmp_path):
    img = _write_blob(tmp_path, "pic.png", PNG_BYTES)
    att = _att(
        img, aid="att_img", media_type="image/png",
        metadata={"width": 512, "height": 512},
    )
    user = _user("Look at this", att)
    assistant, tool_res = _tool_turn([
        ("c1", "render", "Rendered.", [_att(
            img, aid="att_t1", media_type="image/png",
            metadata={"width": 256, "height": 256},
        )]),
    ])
    conv = (_sys(), user, assistant, tool_res)

    cache = ProjectionCache()
    projected = cache.project(conv)

    # Neutral descriptors only: no base64, no capability/budget decisions.
    u_proj = projected[id(user)]
    assert len(u_proj.attachments) == 1
    assert u_proj.attachments[0].attachment_id == "att_img"
    assert u_proj.passages == (("user", "Look at this"),)
    t_proj = projected[id(tool_res)]
    assert id(tool_res) in t_proj.tool_attachments
    assert t_proj.tool_attachments[id(tool_res)][0].attachment_id == "att_t1"
    encoded_b64 = base64.b64encode(PNG_BYTES).decode("ascii")
    assert encoded_b64 not in repr(projected)

    # Reusing the same ProjectionCache across different models evaluates fresh.
    body_vision = responses.request(
        "m", conv, project=cache.project, capabilities=ALL_CAPS,
    )
    body_text = responses.request(
        "m", conv, project=cache.project, capabilities=TEXT_ONLY_CAPS,
    )
    assert isinstance(body_vision["input"][0]["content"], list)
    assert any(
        p.get("type") == "input_image" for p in body_vision["input"][0]["content"]
    )
    assert isinstance(body_text["input"][0]["content"], str)
    assert "does not support image input" in body_text["input"][0]["content"]


def test_responses_user_and_tool_multimodal_delivery(tmp_path):
    img = _write_blob(tmp_path, "chart.png", PNG_BYTES)
    pdf = _write_blob(tmp_path, "spec.pdf", PDF_BYTES)
    wav = _write_blob(tmp_path, "clip.wav", WAV_BYTES)
    ogg = _write_blob(tmp_path, "voice.ogg", OGG_BYTES)
    ref_img = _write_blob(tmp_path, "deliverable.png", PNG_BYTES)

    user = _user(
        "Inspect these.",
        _att(img, aid="a1", media_type="image/png",
             metadata={"width": 400, "height": 300}),
        _att(pdf, aid="a2", media_type="application/pdf", metadata={"pages": 2}),
        _att(wav, aid="a3", media_type="audio/wav",
             metadata={"duration_seconds": 3.5}),
        _att(ogg, aid="a4", media_type="audio/ogg",
             metadata={"duration_seconds": 2.0}),
        _att(ref_img, aid="a5", media_type="image/png", delivery="reference",
             metadata={"width": 400, "height": 300}),
    )
    assistant, tool_res = _tool_turn([
        ("call_1", "viewer", "Page 1", [
            _att(img, aid="t1", media_type="image/png",
                 metadata={"width": 512, "height": 512}),
            _att(pdf, aid="t2", media_type="application/pdf",
                 metadata={"pages": 1}),
            _att(wav, aid="t3", media_type="audio/wav",
                 metadata={"duration_seconds": 1.0}),
        ]),
    ])
    conv = (_sys(), user, assistant, tool_res)
    body = responses.request("prism", conv, capabilities=ALL_CAPS)

    # User message carries input_text, input_image, input_file, and references
    # (audio withheld on generic Responses; delivery="reference" stays text ref).
    user_msg = body["input"][0]
    assert user_msg["type"] == "message" and user_msg["role"] == "user"
    kinds = [part["type"] for part in user_msg["content"]]
    assert "input_text" in kinds
    assert "input_image" in kinds
    assert "input_file" in kinds
    # Generic Responses never emits an invalid top-level input_audio item.
    assert not any(item.get("type") == "input_audio" for item in body["input"])
    user_texts = "\n".join(
        p["text"] for p in user_msg["content"] if p["type"] == "input_text"
    )
    assert "clip.wav" in user_texts
    assert "voice.ogg" in user_texts
    assert "deliverable.png" in user_texts
    assert len([p for p in user_msg["content"] if p["type"] == "input_image"]) == 1

    # Tool function_call_output carries input_text + input_image + input_file,
    # while audio is withheld in tool outputs on Responses.
    [fco] = [item for item in body["input"] if item["type"] == "function_call_output"]
    assert isinstance(fco["output"], list)
    fco_types = [p["type"] for p in fco["output"]]
    assert fco_types == ["input_text", "input_image", "input_file", "input_text"]
    assert "clip.wav" in fco["output"][3]["text"]
    assert "not carried in tool turns" in fco["output"][3]["text"]


def test_chat_completions_user_and_post_batch_attributed_tool_images(tmp_path):
    img1 = _write_blob(tmp_path, "first.png", PNG_BYTES)
    img2 = _write_blob(tmp_path, "second.png", PNG_BYTES + b"2")
    wav = _write_blob(tmp_path, "note.wav", WAV_BYTES)
    pdf = _write_blob(tmp_path, "doc.pdf", PDF_BYTES)

    user = _user(
        "Check these",
        _att(img1, aid="u_img", media_type="image/png",
             metadata={"width": 320, "height": 240}),
        _att(wav, aid="u_wav", media_type="audio/wav",
             metadata={"duration_seconds": 2.0}),
        _att(pdf, aid="u_pdf", media_type="application/pdf",
             metadata={"pages": 1}),
    )
    # Multi-tool batch returning images from two different tool calls.
    turn = _tool_turn([
        ("call_a", "render_slide", "Slide 1 text", [
            _att(img1, aid="t_img1", media_type="image/png",
                 metadata={"width": 512, "height": 512}),
        ]),
        ("call_b", "render_chart", "Chart 2 text", [
            _att(img2, aid="t_img2", media_type="image/png",
                 metadata={"width": 512, "height": 512}),
        ]),
    ])
    conv = (_sys(), user, *turn)
    body = chat_completions.request("vision-m", conv, capabilities=ALL_CAPS)
    msgs = body["messages"]

    # User turn carries text + image_url + input_audio + file (since ALL_CAPS pdf=True).
    assert msgs[1]["role"] == "user"
    u_types = [p["type"] for p in msgs[1]["content"]]
    assert u_types == ["text", "image_url", "input_audio", "file"]

    # Assistant tool_calls followed strictly by BOTH role="tool" text messages,
    # then ONE attributed synthetic role="user" message carrying both images!
    assert msgs[2]["role"] == "assistant"
    assert len(msgs[2]["tool_calls"]) == 2
    assert msgs[3]["role"] == "tool" and msgs[3]["tool_call_id"] == "call_a"
    assert isinstance(msgs[3]["content"], str)
    assert msgs[4]["role"] == "tool" and msgs[4]["tool_call_id"] == "call_b"
    assert isinstance(msgs[4]["content"], str)
    assert msgs[5]["role"] == "user"
    followup = msgs[5]["content"]
    assert len(followup) == 4
    assert followup[0]["type"] == "text"
    assert "render_slide" in followup[0]["text"]
    assert "call_a" in followup[0]["text"]
    assert "first.png" in followup[0]["text"]
    assert followup[1]["type"] == "image_url"
    assert followup[2]["type"] == "text"
    assert "render_chart" in followup[2]["text"]
    assert "call_b" in followup[2]["text"]
    assert "second.png" in followup[2]["text"]
    assert followup[3]["type"] == "image_url"
    assert len(msgs) == 6

    # Durable history entries retain origin="tool" on the tool results.
    assert turn[1].origin == "tool"
    assert turn[2].origin == "tool"


def test_google_interactions_user_and_tool_multimodal_delivery(tmp_path):
    img = _write_blob(tmp_path, "shot.png", PNG_BYTES)
    wav = _write_blob(tmp_path, "voice.ogg", OGG_BYTES)
    vid = _write_blob(tmp_path, "clip.mp4", MP4_BYTES)
    pdf = _write_blob(tmp_path, "paper.pdf", PDF_BYTES)

    user = _user(
        "Analyze all four.",
        _att(img, aid="g1", media_type="image/png",
             metadata={"width": 300, "height": 300}),
        _att(wav, aid="g2", media_type="audio/ogg",
             metadata={"duration_seconds": 4.0}),
        _att(vid, aid="g3", media_type="video/mp4",
             metadata={"duration_seconds": 3.0}),
        _att(pdf, aid="g4", media_type="application/pdf", metadata={"pages": 2}),
    )
    turn = _tool_turn([
        ("fc_1", "capture", "Captured frame.", [
            _att(img, aid="gt1", media_type="image/png",
                 metadata={"width": 640, "height": 480}),
            _att(vid, aid="gt2", media_type="video/mp4",
                 metadata={"duration_seconds": 2.0}),
        ]),
    ])
    conv = (_sys(), user, *turn)
    body = google_interactions.request(
        "aurora", conv, capabilities=ALL_CAPS,
    )

    u_step = body["input"][0]
    assert u_step["type"] == "user_input"
    assert [p["type"] for p in u_step["content"]] == [
        "text", "image", "audio", "video", "document",
    ]
    assert u_step["content"][1]["mime_type"] == "image/png"
    assert u_step["content"][2]["mime_type"] == "audio/ogg"
    assert u_step["content"][3]["mime_type"] == "video/mp4"
    assert u_step["content"][4]["mime_type"] == "application/pdf"

    [fres] = [s for s in body["input"] if s["type"] == "function_result"]
    assert isinstance(fres["result"], list)
    assert [p["type"] for p in fres["result"]] == ["text", "image", "video"]


def test_unknown_attempts_bounded_attachments_but_explicit_refusal_missing_or_unbounded_withholds(tmp_path):
    img = _write_blob(tmp_path, "only.png", PNG_BYTES)
    missing = tmp_path / "gone.png"
    # 1. Attachment-only user message (empty text) still emits a user turn.
    att_ok = _att(
        img, aid="ok1", media_type="image/png",
        metadata={"width": 256, "height": 256},
    )
    conv_only = (_sys(), _user("", att_ok))
    for api in (responses, chat_completions, google_interactions):
        body = api.request("m", conv_only, capabilities=ALL_CAPS)
        wire_json = json.dumps(body)
        assert base64.b64encode(PNG_BYTES).decode() in wire_json

    # 2. Try an undeclared input when the adapter accepts it and its size is known.
    for api in (responses, chat_completions, google_interactions):
        body = api.request("m", conv_only, capabilities=UNKNOWN_CAPS)
        wire_json = json.dumps(body)
        assert base64.b64encode(PNG_BYTES).decode() in wire_json
        assert "support is unknown" not in wire_json

    # 3. Explicit False capability NEVER sends natively.
    for api in (responses, chat_completions, google_interactions):
        body = api.request("m", conv_only, capabilities=TEXT_ONLY_CAPS)
        wire_json = json.dumps(body)
        assert base64.b64encode(PNG_BYTES).decode() not in wire_json
        assert "does not support image input" in wire_json

    # 4. Missing validated dimensions (unbounded) withheld when no native counter.
    att_unbounded = _att(img, aid="unb", media_type="image/png", metadata={})
    body_unb = responses.request(
        "m", (_sys(), _user("hi", att_unbounded)), capabilities=ALL_CAPS,
    )
    assert "no trusted token bound" in json.dumps(body_unb)
    assert base64.b64encode(PNG_BYTES).decode() not in json.dumps(body_unb)

    # 5. Missing blob on disk withheld cleanly.
    att_missing = _att(
        missing, aid="miss", media_type="image/png",
        metadata={"width": 100, "height": 100},
    )
    body_miss = responses.request(
        "m", (_sys(), _user("hi", att_missing)), capabilities=ALL_CAPS,
    )
    assert "unavailable on disk" in json.dumps(body_miss)


@pytest.mark.parametrize("name, mime, svg_data", [
    pytest.param("drawing.svg", "image/svg+xml", svg_with_license(0), id="svg"),
    pytest.param("drawing.SVG", "image/png", svg_with_license(0), id="suffix"),
    pytest.param("looks-like.png", "image/png", svg_with_license(0), id="root"),
    *(pytest.param("vector.png", "image/png", svg_with_license(size),
                   id=f"license-{size}") for size in SVG_LICENSE_BYTES),
    pytest.param("drawing.png", "image/png", WHITESPACE_PADDED_SVG,
                 id="whitespace-only-prefix"),
])
def test_svg_is_a_reference_in_chat_and_keeps_text_token_calibration_clean(
    tmp_path, name, mime, svg_data,
):
    svg = _write_blob(tmp_path, name, svg_data)
    attached = _att(
        svg, aid="svg-fixture", media_type=mime,
        metadata={"width": 512, "height": 512},
    )
    user = _user("Describe this " * 200, attached)
    assert not room.entry_has_inline_media(user)
    assert room.attachment_tokens(attached) == room.tokens(entries.project(attached))

    for api in (responses, chat_completions, google_interactions):
        wire = json.dumps(api.request("m", (_sys(), user), capabilities=ALL_CAPS))
        assert name in wire and "image/svg+xml" in wire
        assert "is not an accepted inline format on this API" in wire
        assert base64.b64encode(svg_data).decode() not in wire
        assert "fixture text" not in wire

    def reply(entry_id, prompt_tokens):
        return entries.make(
            "assistant_reply", id=entry_id, origin="model",
            fields={"prompt_tokens": prompt_tokens},
        )

    calibration = [
        timeline.LogRecord(1, reply("first", 1_000)),
        timeline.LogRecord(2, user),
        timeline.LogRecord(3, reply("second", 2_000)),
    ]
    assert room.bytes_a_token(calibration) == room.entry_bytes(user) / 1_000
    png = _write_blob(tmp_path, "sample.png", PNG_BYTES)
    inline = _user("Describe this " * 200, _att(
        png, media_type="image/png", metadata={"width": 512, "height": 512},
    ))
    calibration[1] = timeline.LogRecord(2, inline)
    assert room.entry_has_inline_media(inline)
    assert room.bytes_a_token(calibration) is None
    for api in (responses, chat_completions, google_interactions):
        wire = json.dumps(api.request("m", (_sys(), inline), capabilities=ALL_CAPS))
        assert base64.b64encode(PNG_BYTES).decode() in wire


def test_calibration_scans_many_xml_comments_in_under_50ms(tmp_path):
    path = _write_blob(tmp_path, "looks-like.png", COMMENTED_XML)
    attached = _att(path, media_type="image/png")
    user = _user("Describe this", attached)
    start = time.perf_counter()
    assert room.entry_has_inline_media(user)
    assert time.perf_counter() - start < 0.05


def test_model_switch_and_fallback_reevaluate_auto_without_losing_attachments(
    tmp_path,
):
    img = _write_blob(tmp_path, "diagram.png", PNG_BYTES)
    att = _att(
        img, aid="att_diag", media_type="image/png",
        metadata={"width": 512, "height": 512},
    )
    paths.models_file().write_text(
        '[vision_srv]\n'
        'url = "http://localhost:8001/v1"\n'
        'api = "chat_completions"\n'
        'context_window = 65536\n'
        'capabilities = { input = { text = true, image = true }, '
        'output = { text = true }, tool_calling = true }\n'
        '[text_srv]\n'
        'url = "http://localhost:8002/v1"\n'
        'api = "chat_completions"\n'
        'context_window = 65536\n'
        'capabilities = { input = { text = true, image = false }, '
        'output = { text = true }, tool_calling = true }\n'
    )
    servers.CACHE.clear()
    from openai import APIConnectionError
    import httpx2

    req = httpx2.Request("POST", "http://localhost:8001/v1/chat/completions")
    main_client = ScriptedModel([
        {"raise": APIConnectionError(request=req)},
        {"content": "Main vision saw it on turn 2."},
    ])
    spare_client = ScriptedModel([
        {"content": "Fallback text handled turn 1."},
    ])
    session = assembly.make_session(
        "vision_srv/v1",
        tmp_path / "logs",
        client=main_client,
        fallback_model="text_srv/t1",
        fallback_client=spare_client,
        mode="full",
        workspace=tmp_path / "ws",
        limits={"model_retry_seconds": 0, "model_retries": 0},
    )
    turn1 = session.open_turn("What is in this diagram?", carried={"entries": (att,)})
    assert session.run(turn1) == "answered"

    # Turn 1 fell back to text_srv/t1 -> image withheld (reference text sent).
    fallback_msgs = spare_client.calls[0]
    assert isinstance(fallback_msgs[1]["content"], str)
    assert "does not support image input" in fallback_msgs[1]["content"]
    assert base64.b64encode(PNG_BYTES).decode() not in json.dumps(fallback_msgs)

    # Turn 2 returns to main vision_srv/v1 -> original attachment is STILL in the
    # Entry log and is now delivered natively as image_url!
    assert session.run_turn("Look closer now.") == "answered"
    main_turn2_msgs = main_client.calls[1]
    user_turn1_msg = next(
        m for m in main_turn2_msgs
        if m["role"] == "user" and isinstance(m["content"], list)
    )
    assert any(p["type"] == "image_url" for p in user_turn1_msg["content"])
    assert base64.b64encode(PNG_BYTES).decode() in json.dumps(user_turn1_msg)


def test_chat_completions_session_delivers_native_pdf_and_non_empty_tool_note(
    tmp_path,
):
    pdf = _write_blob(tmp_path, "spec.pdf", PDF_BYTES)
    pdf_att = _att(
        pdf, aid="att_cc_pdf", media_type="application/pdf",
        metadata={"pages": 2},
    )
    img = _write_blob(tmp_path, "chart.png", PNG_BYTES)
    img_att = _att(
        img, aid="att_cc_img", media_type="image/png",
        metadata={"width": 512, "height": 512},
    )
    paths.models_file().write_text(
        '[cc_pdf]\n'
        'url = "http://localhost:8011/v1"\n'
        'api = "chat_completions"\n'
        'context_window = 65536\n'
        'capabilities = { input = { text = true, image = true, pdf = true }, '
        'output = { text = true }, tool_calling = true }\n'
        '[cc_nopdf]\n'
        'url = "http://localhost:8012/v1"\n'
        'api = "chat_completions"\n'
        'context_window = 65536\n'
        'capabilities = { input = { text = true, image = true }, '
        'output = { text = true }, tool_calling = true }\n'
    )
    servers.CACHE.clear()
    client = ScriptedModel([{"content": "Read the PDF."}])
    session = assembly.make_session(
        "cc_pdf/m1",
        tmp_path / "logs",
        client=client,
        mode="full",
        workspace=tmp_path / "ws",
        limits={"model_retry_seconds": 0},
    )
    assert session.model.capabilities.supports_input("pdf")
    turn = session.open_turn("Review PDF.", carried={"entries": (pdf_att,)})
    assert session.run(turn) == "answered"
    user_msg = client.calls[0][1]
    assert isinstance(user_msg["content"], list)
    file_parts = [p for p in user_msg["content"] if p["type"] == "file"]
    assert len(file_parts) == 1
    assert file_parts[0]["file"]["filename"] == "spec.pdf"
    assert file_parts[0]["file"]["file_data"].startswith(
        "data:application/pdf;base64,"
    )

    # Absence of metadata leaves the capability unknown until delivery.
    nopdf_client = ScriptedModel([{"content": "Read the PDF."}])
    nopdf_session = assembly.make_session(
        "cc_nopdf/m1",
        tmp_path / "logs2",
        client=nopdf_client,
        mode="full",
        workspace=tmp_path / "ws",
        limits={"model_retry_seconds": 0},
    )
    assert nopdf_session.model.capabilities.input.pdf is None
    assert not nopdf_session.model.capabilities.supports_input("pdf")
    t2 = nopdf_session.open_turn("Review PDF.", carried={"entries": (pdf_att,)})
    assert nopdf_session.run(t2) == "answered"
    assert nopdf_client.calls[0][1]["content"] == user_msg["content"]

    # Tool result with empty text "" + native image emits a non-empty factual
    # placeholder on role="tool" instead of content="".
    conv = (
        entries.root("system_prompt", "system", text="Sys."),
        entries.make("user_message", id="u1", origin="user", fields={"text": "Go"}),
        entries.make(
            "assistant_reply", id="a1", origin="model",
            entries=(
                entries.make(
                    "tool_call", id="tc1", origin="model",
                    fields={"call_id": "call_empty", "name": "render",
                            "arguments": "{}"},
                ),
            ),
        ),
        entries.make(
            "tool_result", id="tr1", origin="tool",
            fields={"tool": "render", "text": ""},
            links=(entries.Link("answers", "tc1"),),
            entries=(img_att,),
        ),
    )
    msgs = chat_completions.messages(conv, capabilities=ALL_CAPS)
    tool_msg = next(m for m in msgs if m["role"] == "tool")
    assert tool_msg["tool_call_id"] == "call_empty"
    assert tool_msg["content"]
    assert "follow-up message" in tool_msg["content"]
    assert msgs[-1]["role"] == "user"
    assert any(p["type"] == "image_url" for p in msgs[-1]["content"])
