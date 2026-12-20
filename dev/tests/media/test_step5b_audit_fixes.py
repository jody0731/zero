"""Regression tests covering all Topic 7.10 Step 5b audit fixes."""

import base64
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
import socket
import struct
import subprocess
import threading
import time
from types import SimpleNamespace
import wave
import zlib

import httpx2
import pytest
from credential_fixtures import fixture_key, utility_service

import assembly
from apps.http_door import door
from components.attachments.entries import ATTACHMENT_TYPE, make_attachment_entry
from components.attachments.service import AttachmentsService, SessionAttachments
from components.attachments.store import (
    AttachmentStore,
    SCHEMA as ATT_SCHEMA,
    sanitize_media_type,
)
from components.context import compaction
from components.files import reader_worker, tool as files_tool
from components.media import service as media_service_mod, speech as speech_mod
from components.media import tools as media_tools, transcribe as media_transcribe
from components.media.dictation import DictationError, DictationManager
from components.media.entries import make_speech_cache_entry
from components.model import directory, servers
from components.model.apis import (
    ADAPTER_CAPABILITIES,
    images,
    responses,
    stt,
    stt_live,
    tts,
    videos,
)
from components.sandbox.sandbox import Sandbox, Unsandboxed
from core import entries, tools as core_tools
from core.control import Stopped
from core.llm import Draft, Reply
from core.timeline import LogRecord
from dev.evalkit.scripted import ScriptedModel
from dev.tests.attachments.svg_fixtures import (
    SVG_LICENSE_BYTES,
    WHITESPACE_PADDED_SVG,
    svg_with_license,
)
from paths import Paths
from server.admission import Admission, Message
from server.idempotency import (
    DIGEST_VERSION,
    MessageReplies,
    request_hash,
)
from server.runtime import Runtime
from server.services import Principal, Refused
from server.store import Store
import settings


FAKE_MP4 = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + (b"\x00" * 64)
VIDEO_OPERATION_KEY = "fixture/private-video/key"


def _tiny_png():
    def chunk(tag, data):
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", 2, 2, 8, 2, 0, 0, 0)
    raw = b"\x00\xff\x00\x00\x00\xff\x00" * 2
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", zlib.compress(raw))
        + chunk(b"IEND", b"")
    )


def _make_wav(path, seconds=0.2, sample_rate=16000):
    frames = b"\x01\x00" * int(seconds * sample_rate)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(frames)
    return path


def _make_att_service(tmp_path, *, max_file_mb=100, max_store_mb=4096):
    home = Paths(tmp_path / "zero-home")
    home.make()
    db = Store(home.state / "state.sqlite", schemas=(ATT_SCHEMA,))
    runtime = SimpleNamespace(
        store=db,
        paths=home,
        config=lambda: {
            "max_attachment_megabytes": max_file_mb,
            "max_attachment_store_megabytes": max_store_mb,
        },
    )
    svc = AttachmentsService()
    svc.attach(runtime)
    svc.begin()
    return svc, db, home


def _google_video_service(url="https://generativelanguage.googleapis.com/v1beta", *, key="g-secret-key"):
    return utility_service(
        "google",
        "Google Gemini",
        videos.GoogleVideos.endpoint(url),
        videos.GoogleVideos,
        model="cloud-omni",
        key=key,
    )


# ------------------------------------------- #1 & #17: Video durable claiming


def test_video_fail_closed_without_claim_and_no_fallthrough(monkeypatch):
    svc = _google_video_service()
    monkeypatch.setattr(
        media_tools, "available_media_services", lambda cap: {"google": svc},
    )
    posts = 0

    def handler(request):
        nonlocal posts
        if request.method == "POST":
            posts += 1
        return httpx2.Response(200, json={"id": "int-1", "status": "completed"})

    media = media_transcribe.Media(
        transport=httpx2.MockTransport(handler), model_server="google",
    )

    # Absent video_op_claim MUST fail closed without sending a POST.
    no_claim = media_tools.generate_video("Waves", media=media)
    assert no_claim.failed is True
    assert no_claim.fields["outcome"] == "claim_unavailable"
    assert posts == 0

    # Existing "submitted" row WITHOUT handle MUST fail closed, never POST.
    res_sub = media_tools.generate_video(
        "Waves",
        media=media,
        video_op_claim=lambda k, **kw: {
            "status": "submitted", "interaction_id": None, "uri": None,
        },
    )
    assert res_sub.failed is True
    assert res_sub.fields["outcome"] == "unknown_possibly_charged"
    assert posts == 0

    # Existing "completed" row whose attachment cannot resolve MUST fail closed.
    res_comp = media_tools.generate_video(
        "Waves",
        media=media,
        video_op_claim=lambda k, **kw: {
            "status": "completed", "attachment_id": "att_missing",
        },
    )
    assert res_comp.failed is True
    assert res_comp.fields["outcome"] == "completed_attachment_missing"
    assert posts == 0


def test_video_op_key_includes_ordered_reference_images_and_rejects_key_mismatch(
    tmp_path, monkeypatch,
):
    svc_att, _, _ = _make_att_service(tmp_path)
    sess_att = SessionAttachments(svc_att, "s1")
    img_a = tmp_path / "a.png"
    img_b = tmp_path / "b.png"
    img_a.write_bytes(_tiny_png())
    img_b.write_bytes(_tiny_png() + b"extra-b")
    meta_a, _ = sess_att.add_file(img_a, name="a.png")
    meta_b, _ = sess_att.add_file(img_b, name="b.png")

    vid_svc = _google_video_service()
    monkeypatch.setattr(
        media_tools, "available_media_services", lambda cap: {"google": vid_svc},
    )

    ops = {}

    def claim(op_key, **kw):
        if op_key in ops:
            return dict(ops[op_key])
        ops[op_key] = {"status": "claimed", **kw}
        return None

    def update(op_key, **kw):
        ops[op_key].update({k: v for k, v in kw.items() if v is not None})

    posts = 0

    def handler(request):
        nonlocal posts
        if request.method == "POST":
            posts += 1
            return httpx2.Response(200, json={
                "id": f"int-{posts}",
                "status": "completed",
                "steps": [{
                    "type": "model_output",
                    "content": [{
                        "type": "video",
                        "mime_type": "video/mp4",
                        "data": base64.b64encode(FAKE_MP4).decode("ascii"),
                    }],
                }],
            })
        return httpx2.Response(404)

    media = media_transcribe.Media(
        transport=httpx2.MockTransport(handler), model_server="google",
    )

    # Order [A, B] vs [B, A] produce distinct op_keys and do NOT reuse each other.
    r1 = media_tools.generate_video(
        "Animate",
        reference_attachment_ids=[meta_a["attachment_id"], meta_b["attachment_id"]],
        media=media,
        session_attachments=sess_att,
        video_op_claim=claim,
        video_op_update=update,
    )
    r2 = media_tools.generate_video(
        "Animate",
        reference_attachment_ids=[meta_b["attachment_id"], meta_a["attachment_id"]],
        media=media,
        session_attachments=sess_att,
        video_op_claim=claim,
        video_op_update=update,
    )
    assert not r1.failed and not r2.failed
    assert posts == 2

    # Explicit idempotency_key reused with different reference_images is rejected!
    r3 = media_tools.generate_video(
        "Scene",
        reference_attachment_ids=[meta_a["attachment_id"]],
        idempotency_key="clip-key-1",
        media=media,
        session_attachments=sess_att,
        video_op_claim=claim,
        video_op_update=update,
    )
    assert not r3.failed and posts == 3

    r4 = media_tools.generate_video(
        "Scene",
        reference_attachment_ids=[meta_b["attachment_id"]],
        idempotency_key="clip-key-1",
        media=media,
        session_attachments=sess_att,
        video_op_claim=claim,
        video_op_update=update,
    )
    assert r4.failed is True
    assert r4.fields["outcome"] == "key_mismatch"
    assert posts == 3


@pytest.fixture
def video_operations(tmp_path, monkeypatch):
    home = Paths(tmp_path / "video-home")
    home.make()
    cfg = {"max_attachment_megabytes": 100, "max_attachment_store_megabytes": 4096}
    store = Store(
        home.state / "state.sqlite",
        schemas=(ATT_SCHEMA, media_service_mod.MEDIA_SCHEMA),
    )
    runtime = SimpleNamespace(store=store, paths=home, config=lambda: cfg)
    media_service = media_service_mod.MediaService()
    media_service.attach(runtime)
    attachments = AttachmentsService()
    attachments.attach(runtime)
    attachments.begin()
    route = _google_video_service(key=VIDEO_OPERATION_KEY)
    monkeypatch.setattr(
        media_tools, "available_media_services", lambda cap: {"google": route},
    )

    def generate(
        handler, prompt="Orbit", *, stop=None, persist=False, serialize=False,
        idempotency_key="same-key", resolution=None,
    ):
        media = media_transcribe.Media(
            transport=httpx2.MockTransport(handler), model_server="google",
        )
        media.video_poll_interval = 0
        attached = SessionAttachments(attachments, "s1") if persist else None
        return media_tools.generate_video(
            prompt, idempotency_key=idempotency_key, media=media, stop=stop,
            resolution=resolution, session_attachments=attached,
            video_op_claim=lambda key, **fields: media_service._claim_video_op(
                "s1", key, **fields,
            ),
            video_op_update=media_service._update_video_op,
            video_op_lock=media_service._hold_video_op if serialize else None,
        )

    def row():
        result, = store.query("SELECT * FROM media_video_ops")
        return dict(result)

    try:
        yield media_service, generate, row
    finally:
        store.close()


def test_video_initial_rejection_is_reclaimable_once_under_concurrent_retry(
    video_operations,
):
    service, generate, row = video_operations
    post_count = 0
    retry_entered = threading.Event()
    release = threading.Event()

    def handler(request):
        nonlocal post_count
        assert request.method == "POST"
        post_count += 1
        if post_count == 1:
            return httpx2.Response(400, json={"error": {
                "code": "invalid_request",
                "message": (
                    "store=true is required when response format "
                    "has video delivery set to URI."
                ),
            }})
        assert post_count == 2
        retry_entered.set()
        assert release.wait(timeout=2)
        return httpx2.Response(
            200, json={"status": "completed", "id": "second-interaction", "outputs": [
                {"type": "video", "data": base64.b64encode(FAKE_MP4).decode()},
            ]},
        )

    first_attempt = generate(handler)
    assert first_attempt.failed and "store=true is required" in first_attempt.text
    rejected = row()
    assert rejected["status"] == "failed"
    assert all(rejected[field] is None for field in (
        "interaction_id", "uri", "attachment_id",
    ))
    mismatch = generate(handler, "Different prompt")
    assert mismatch.fields["outcome"] == "key_mismatch"
    assert post_count == 1 and row() == rejected

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(generate, handler)
        try:
            assert retry_entered.wait(timeout=2)
            claimed = row()
            assert claimed["status"] == "claimed"
            assert claimed["created_at"] == rejected["created_at"]
            assert claimed["updated_at"] > rejected["updated_at"]
            second = pool.submit(generate, handler).result(timeout=2)
            assert second.fields["outcome"] == "unknown_possibly_charged"
        finally:
            release.set()
        assert not first.result(timeout=2).failed

    completed = row()
    assert post_count == 2 and completed["status"] == "completed"
    service._update_video_op(
        completed["op_key"], status="submitted", interaction_id="late-handle",
    )
    service._update_video_op(completed["op_key"], status="failed")
    assert row() == completed


def test_video_status_survives_recursion_error_and_the_failed_claim_reclaims(
    video_operations,
):
    _, generate, row = video_operations

    class NestedError(httpx2.Response):
        def json(self):
            raise RecursionError("offline fixture exceeded the JSON decoder depth")

    def reject(request):
        return NestedError(400)

    with pytest.raises(videos.VideoError) as error:
        videos.GoogleVideos.generate(
            _google_video_service(), "Orbit", transport=httpx2.MockTransport(reject),
        )
    assert error.value.status_code == 400
    assert str(error.value) == "HTTP 400 (Bad Request)."
    result = generate(reject)
    assert result.failed and result.text.endswith("HTTP 400 (Bad Request).")
    assert row()["status"] == "failed"

    def accept(request):
        assert request.method == "POST"
        return httpx2.Response(200, json={"status": "completed", "outputs": [
            {"type": "video", "data": base64.b64encode(FAKE_MP4).decode()},
        ]})

    assert not generate(accept).failed
    assert row()["status"] == "completed"


def test_rejected_video_uri_never_persists_or_leaks_on_retry(video_operations):
    _, generate, row = video_operations
    seen = []
    private = "fixture-uri-credential"
    uri = f"https://{private}@generativelanguage.googleapis.com/clip"

    def handler(request):
        seen.append(request.method)
        assert request.url.path in (
            "/v1beta/interactions", "/v1beta/interactions/fixture",
        )
        return httpx2.Response(200, json={"status": "completed", "id": "fixture",
                                         "outputs": [{"type": "video", "uri": uri}]})

    for attempt in range(2):
        answer = generate(handler)
        assert answer.failed
        assert "embedded credentials" in answer.text
        assert private not in answer.text and private not in repr(answer.fields)
        assert row()["status"] == "submitted"
        assert row()["interaction_id"] == "fixture" and row()["uri"] is None
    assert seen == ["POST", "GET"]


@pytest.mark.parametrize("source, suffix", [
    ("submission", f"?key={VIDEO_OPERATION_KEY}"),
    ("metadata", f"?key={VIDEO_OPERATION_KEY}"),
    ("metadata", f"?key={VIDEO_OPERATION_KEY.replace('/', '%2f')}"),
    ("redirect", f"#secret={VIDEO_OPERATION_KEY.replace('/', '%2F')}"),
    ("submission", "?secret=" + VIDEO_OPERATION_KEY.replace("/", r"\/", 1)),
])
def test_video_rejects_query_and_fragment_before_request_or_persistence(
    video_operations, source, suffix,
):
    service, generate, row = video_operations
    configured_host = "generativelanguage.googleapis.com"
    uri = f"https://{configured_host}/v1beta/files/fixture"
    rejected_uri = uri + suffix
    paths = []

    def handler(request):
        assert request.url.host == configured_host
        assert request.headers["x-goog-api-key"] == VIDEO_OPERATION_KEY
        assert not request.url.query
        paths.append((request.method, request.url.path))
        if request.method == "POST" or request.url.path.endswith("/interactions/job"):
            return httpx2.Response(200, json={
                "status": "completed", "id": "job",
                "outputs": [{"type": "video", "uri": (
                    rejected_uri if source == "submission" else uri
                )}],
            })
        if source == "redirect":
            return httpx2.Response(302, headers={"Location": rejected_uri})
        return httpx2.Response(200, json={
            "state": "ACTIVE", "downloadUri": rejected_uri,
        })

    for _ in range(2):
        result = generate(handler, persist=True, serialize=True)
        diagnostic = "redirected" if source == "redirect" else "unexpected query or fragment"
        assert result.failed and diagnostic in result.text
        assert row()["status"] == "submitted" and row()["interaction_id"] == "job"
        assert row()["uri"] == (None if source == "submission" else uri)
        assert "uri" not in result.fields
        for value in (result.text, repr(result.fields), repr(row())):
            assert "private-video" not in value
        assert not service.runtime.store.query("SELECT id FROM attachments")
    retries = [("GET", "/v1beta/interactions/job")] if source == "submission" else [
        ("GET", "/v1beta/files/fixture"),
    ] * 2
    assert paths == [("POST", "/v1beta/interactions"), *retries]


@pytest.mark.parametrize("encoding, bom", [
    ("utf-16-le", b"\xff\xfe"), ("utf-16-be", b"\xfe\xff"),
])
@pytest.mark.parametrize("document", [
    '{"error":"upstream failure"}', "<!DOCTYPE html><html>upstream failure</html>",
])
def test_utf16_video_document_preserves_submission_and_publishes_nothing(
    video_operations, encoding, bom, document,
):
    service, generate, row = video_operations
    methods = []
    uri = "https://generativelanguage.googleapis.com/v1beta/files/clip"

    def handler(request):
        methods.append(request.method)
        if request.method == "POST":
            return httpx2.Response(200, json={
                "status": "completed", "id": "fixture",
                "outputs": [{"type": "video", "uri": uri}],
            })
        padded_document = " \t" * 1400 + document
        return httpx2.Response(
            200,
            content=bom + padded_document.encode(encoding),
            headers={"Content-Type": "application/octet-stream"},
        )

    for attempt in range(2):
        result = generate(handler, persist=True, serialize=True)
        assert result.failed and "document instead of video" in result.text
        assert row()["status"] == "submitted" and row()["uri"] == uri
        assert row()["interaction_id"] == "fixture"
        assert not service.runtime.store.query("SELECT id FROM attachments")
    assert methods == ["POST", "GET", "GET"]


def test_submitted_video_retry_reuses_the_first_published_attachment(
    video_operations, monkeypatch,
):
    service, generate, row = video_operations
    downloading = threading.Event()
    retry_admitted = threading.Event()
    release = threading.Event()
    methods = []
    requested_locks = []
    hold = service._hold_video_op

    def observe_lock(op_key, *, stop):
        requested_locks.append(op_key)
        if len(requested_locks) == 2:
            retry_admitted.set()
        return hold(op_key, stop=stop)

    def handler(request):
        methods.append(request.method)
        if request.method == "POST":
            return httpx2.Response(200, json={
                "id": "pending-video", "status": "completed", "outputs": [{
                    "type": "video",
                    "uri": "https://generativelanguage.googleapis.com/v1beta/files/v",
                }],
            })
        downloading.set()
        assert release.wait(timeout=2)
        return httpx2.Response(200, content=FAKE_MP4, headers={
            "content-type": "application/octet-stream",
        })

    monkeypatch.setattr(service, "_hold_video_op", observe_lock)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(generate, handler, persist=True, serialize=True)
        try:
            assert downloading.wait(timeout=2)
            assert row()["status"] == "submitted"
            second = pool.submit(generate, handler, persist=True, serialize=True)
            assert retry_admitted.wait(timeout=2)
            assert not second.done()
        finally:
            release.set()
        results = [future.result(timeout=2) for future in (first, second)]

    completed = row()
    (attachment,) = service.runtime.store.query("SELECT id FROM attachments")
    attachment_id = attachment["id"]
    assert methods == ["POST", "GET"]
    assert completed["status"] == "completed"
    assert completed["attachment_id"] == attachment_id
    assert [result.fields["attachment_id"] for result in results] == [attachment_id] * 2
    assert {result.fields["outcome"] for result in results} == {
        "completed", "reused_completed",
    }
    assert service._update_video_op(
        completed["op_key"], status="completed", attachment_id="losing-attachment",
    ) == attachment_id
    assert row() == completed


def test_video_field_delimiter_collision_fails_closed(video_operations):
    _, generate, row = video_operations
    posts = []
    prompts = ("render\x1fwide", "render")
    resolutions = ("720p", "wide\x1f720p")
    assert "\x1f".join((prompts[0], resolutions[0])) == "\x1f".join(
        (prompts[1], resolutions[1]),
    )

    def rejected(request):
        assert request.method == "POST"
        posts.append(request)
        return httpx2.Response(400)

    assert generate(rejected, prompts[0], resolution=resolutions[0]).failed
    first = row()
    second = generate(rejected, prompts[1], resolution=resolutions[1])
    assert second.fields["outcome"] == "key_mismatch"
    assert len(posts) == 1 and row() == first


@pytest.mark.parametrize("idempotency_key", ["same-key", None])
def test_video_existing_legacy_fingerprint_fails_closed(
    video_operations, idempotency_key,
):
    service, generate, row = video_operations
    route = _google_video_service()
    previous = hashlib.sha256("\x1f".join(
        (route.name, route.model, "Orbit", "", "", "", ""),
    ).encode()).hexdigest()
    if idempotency_key is None:
        parts = ("standalone", "auto", previous)
    else:
        parts = ("standalone", "explicit", idempotency_key)
    operation_key = hashlib.sha256("\x1f".join(parts).encode()).hexdigest()
    service._claim_video_op(
        "s1", operation_key, service=route.name, model=route.model,
        prompt_sha256=previous,
    )
    service._update_video_op(operation_key, status="failed")
    saved = row()
    result = generate(
        lambda request: pytest.fail("a legacy claim cannot be reused"),
        idempotency_key=idempotency_key,
    )
    assert result.fields["outcome"] == "key_mismatch" and row() == saved


@pytest.mark.parametrize("data, expected_type", [
    pytest.param(svg_with_license(SVG_LICENSE_BYTES[0]), "image/svg+xml",
                 id="license"),
    pytest.param(svg_with_license(SVG_LICENSE_BYTES[1]), "image/svg+xml",
                 id="root-past-cap"),
    pytest.param(WHITESPACE_PADDED_SVG, "image/svg+xml", id="whitespace-only-prefix"),
    pytest.param(_tiny_png(), "image/png", id="raster"),
])
def test_chunked_upload_checks_svg_through_the_full_header_cap(
    tmp_path, data, expected_type,
):
    service, store, _ = _make_att_service(tmp_path)
    try:
        split = min(len(data) // 2, 4096)
        start = service.store.upload_chunk(
            store, owner_key="local", name="drawing.png", media_hint="image/png",
            data_bytes=data[:split], final=False,
        )
        completed = service.store.upload_chunk(
            store, owner_key="local", upload_id=start["upload_id"],
            offset=split, data_bytes=data[split:], final=True,
        )
        attachment = completed["attachment"]
        assert attachment["media_type"] == expected_type
        assert service.store.read_chunk(attachment["sha256"]) == (
            data, len(data), True,
        )
    finally:
        store.close()


@pytest.mark.parametrize("name, data", [
    pytest.param("legacy.SVG", svg_with_license(0), id="suffix"),
    pytest.param("legacy.png", svg_with_license(0), id="root"),
    *(pytest.param("drawing.png", svg_with_license(size), id=f"license-{size}")
      for size in SVG_LICENSE_BYTES),
    pytest.param("drawing.png", WHITESPACE_PADDED_SVG, id="whitespace-only-prefix"),
])
def test_legacy_svg_attachment_is_never_sent_as_a_raster_input(
    tmp_path, monkeypatch, name, data,
):
    svg = tmp_path / name
    svg.write_bytes(data)
    service, store, _ = _make_att_service(tmp_path)
    attachments = SessionAttachments(service, "s1")
    try:
        meta, _ = attachments.add_file(svg)
        assert meta["media_type"] == "image/svg+xml"
        attachment_id = meta["attachment_id"]
        store.write(lambda db: db.execute(
            "UPDATE attachments SET media_type = 'image/png' WHERE id = ?",
            (attachment_id,),
        ))
        assert attachments.resolve(attachment_id)["media_type"] == "image/png"
        routes = {
            "image": utility_service(
                "google", "Google", "https://image.example/",
                images.GoogleImages, model="fixture", key="image-key",
            ),
            "video": _google_video_service(),
        }

        def request(request):
            pytest.fail("legacy SVG must not reach an image or video provider")

        monkeypatch.setattr(
            media_tools, "available_media_services",
            lambda capability: {"google": routes[capability]},
        )
        media = media_transcribe.Media(
            model_server="google", transport=httpx2.MockTransport(request),
        )
        image = media_tools.generate_image(
            "Edit", source_attachment_ids=[attachment_id], media=media,
            session_attachments=attachments,
        )
        video = media_tools.generate_video(
            "Animate", reference_attachment_ids=[attachment_id], media=media,
            session_attachments=attachments,
            video_op_claim=lambda *args, **fields: None,
        )
        for result in (image, video):
            assert result.failed and "unsupported" in result.text
            assert "image/svg+xml" in result.text or "SVG" in result.text
    finally:
        store.close()


@pytest.mark.parametrize("status", [401, 403, 404, 422])
def test_only_definitive_initial_video_rejections_release_the_claim(
    video_operations, status,
):
    _, generate, row = video_operations

    def handler(request):
        assert request.method == "POST"
        return httpx2.Response(status)

    assert generate(handler).failed
    assert row()["status"] == "failed"


@pytest.mark.parametrize(
    "failure", [408, 409, 429, 503, "timeout", "connection", "malformed"],
)
def test_ambiguous_video_post_keeps_the_claim(video_operations, failure):
    _, generate, row = video_operations
    methods = []

    def handler(request):
        methods.append(request.method)
        if failure == "connection":
            raise httpx2.ConnectError("raw transport data")
        if failure == "timeout":
            raise httpx2.ReadTimeout("raw timeout data")
        if failure == "malformed":
            return httpx2.Response(200, json="unexpected")
        return httpx2.Response(failure)

    assert generate(handler).failed
    assert row()["status"] == "claimed"
    assert generate(handler).fields["outcome"] == "unknown_possibly_charged"
    assert methods == ["POST"]


def test_video_stop_keeps_the_claim_even_if_the_late_post_is_rejected(video_operations):
    _, generate, row = video_operations
    stop = threading.Event()
    entered = threading.Event()
    release = threading.Event()
    responded = threading.Event()

    def submit(request):
        entered.set()
        assert release.wait(timeout=2)
        responded.set()
        return httpx2.Response(400)

    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(generate, submit, stop=stop)
        try:
            assert entered.wait(timeout=2)
            stop.set()
            with pytest.raises(Stopped):
                pending.result(timeout=2)
            assert row()["status"] == "claimed"
        finally:
            release.set()
    assert responded.wait(timeout=2)
    retried = generate(lambda request: pytest.fail("the stopped POST owns the claim"))
    assert retried.fields["outcome"] == "unknown_possibly_charged"
    assert row()["status"] == "claimed"


def test_video_retrieval_4xx_keeps_submitted_handle(video_operations):
    service, generate, row = video_operations
    methods = []

    def handler(request):
        methods.append(request.method)
        if request.method == "POST":
            return httpx2.Response(200, json={"id": "upstream", "status": "pending"})
        return httpx2.Response(404)

    assert generate(handler).failed
    submitted = row()
    assert submitted["status"] == "submitted"
    assert submitted["interaction_id"] == "upstream"
    service._update_video_op(submitted["op_key"], status="failed")
    assert row() == submitted
    assert generate(handler).fields["outcome"] == "prior_handle_failed"
    assert methods == ["POST", "GET", "GET"]


@pytest.mark.parametrize("field", ["interaction_id", "uri", "attachment_id"])
def test_video_failed_rows_with_any_saved_handle_are_never_reclaimed(
    video_operations, field,
):
    service, generate, row = video_operations

    def rejected(request):
        return httpx2.Response(400)

    assert generate(rejected).failed
    operation = row()
    service.runtime.store.write(lambda db: db.execute(
        f"UPDATE media_video_ops SET {field} = ? WHERE op_key = ?",
        ("saved-handle", operation["op_key"]),
    ))
    original = row()
    result = generate(lambda request: pytest.fail("a saved handle forbids resubmit"))
    assert result.fields["outcome"] == "unknown_possibly_charged"
    assert row() == original


# ----------------------------- #2, #9, #16: Videos URI origin, schema, stop


def test_video_download_rejects_unexpected_origin_and_never_leaks_key():
    leaked = []

    def handler(request):
        if request.url.host != "generativelanguage.googleapis.com":
            leaked.append((str(request.url), request.headers.get("x-goog-api-key")))
            return httpx2.Response(200, content=FAKE_MP4)
        if request.method == "POST":
            return httpx2.Response(200, json={
                "id": "int-evil",
                "status": "completed",
                "steps": [{
                    "type": "model_output",
                    "content": [{
                        "type": "video",
                        "mime_type": "video/mp4",
                        "uri": "https://evil.example/steal-key.mp4",
                    }],
                }],
            })
        return httpx2.Response(404)

    svc = _google_video_service()
    with pytest.raises(videos.VideoError, match="origin"):
        videos.GoogleVideos.generate(
            svc, "test", transport=httpx2.MockTransport(handler),
        )
    assert leaked == []

    # Resume also rejects cross-origin, http downgrade, and embedded userinfo.
    for bad_uri in (
        "https://evil.example/v.mp4",
        "http://generativelanguage.googleapis.com/v1beta/files/v1",
        "https://user:pass@generativelanguage.googleapis.com/v1beta/files/v1",
        "file:///etc/passwd",
    ):
        with pytest.raises(videos.VideoError):
            videos.GoogleVideos.resume(
                svc, uri=bad_uri, transport=httpx2.MockTransport(handler),
            )
    assert leaked == []


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_video_redirect_is_reported_without_a_second_request(status):
    seen = []

    def handler(request):
        seen.append((str(request.url), request.headers.get("x-goog-api-key")))
        return httpx2.Response(status, headers={
            "Location": "https://media.googleapis.com/v1beta/files/other",
            "Set-Cookie": "auth=fixture-cookie; Domain=.googleapis.com; Path=/",
        })

    service = _google_video_service()
    uri = "https://generativelanguage.googleapis.com/v1beta/files/original"
    with pytest.raises(videos.VideoError, match=f"HTTP {status}.*redirected"):
        videos.GoogleVideos.resume(service, uri=uri, transport=httpx2.MockTransport(handler))
    assert seen == [(uri, fixture_key(service))]


@pytest.mark.parametrize(
    "location",
    [
        "https://outside.example/clip",
        "https://media.googleapis.com.example/clip",
        "https://127.0.0.1/clip",
        "https://[::1]/clip",
        "https://printer.local/clip",
        "https://user:password@media.googleapis.com/clip",
        "http://generativelanguage.googleapis.com/clip",
        "ftp://generativelanguage.googleapis.com/clip",
    ],
)
def test_video_rejects_untrusted_redirects_and_file_download_uris(location):
    service = _google_video_service()
    seen = []
    origin = "https://generativelanguage.googleapis.com"

    def handler(request):
        seen.append(str(request.url))
        if request.url.path == "/v1beta/files/original":
            return httpx2.Response(308, headers={"Location": location})
        assert request.url.path == "/v1beta/files/generated"
        return httpx2.Response(200, json={"state": "ACTIVE", "downloadUri": location})

    for uri in (f"{origin}/v1beta/files/original", "files/generated"):
        with pytest.raises(videos.VideoError):
            videos.GoogleVideos.resume(
                service, uri=uri, transport=httpx2.MockTransport(handler),
            )
    assert seen == [f"{origin}/v1beta/files/original", f"{origin}/v1beta/files/generated"]


def test_video_default_client_does_not_pre_resolve_clash_fake_ip(monkeypatch):
    dns_calls = []

    def resolve(host, port, *, type):
        dns_calls.append(host)
        return [(None, type, None, "", ("198.18.0.1", port))]

    def send(client, request, *, stream):
        assert stream
        assert request.headers["x-goog-api-key"] == "g-secret-key"
        return httpx2.Response(200, content=FAKE_MP4, request=request,
                               headers={"Content-Type": "video/mp4"})

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    monkeypatch.setattr(httpx2.Client, "send", send)
    answer = videos.GoogleVideos.resume(
        _google_video_service(), uri="https://generativelanguage.googleapis.com/v1beta/files/clip",
    )
    assert answer.data == FAKE_MP4
    assert dns_calls == []


def test_video_default_client_keeps_environment_proxy_without_retries(monkeypatch):
    for name in ("all_proxy", "https_proxy", "http_proxy", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.upper(), raising=False)
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example:8181")

    def send(client, request, *, stream):
        proxies = [
            transport._pool for pattern, transport in client._mounts.items()
            if pattern.pattern == "https://" and transport is not None
        ]
        proxy, = proxies
        assert proxy._proxy_url.host == b"proxy.example"
        assert proxy._proxy_url.port == 8181
        assert proxy._retries == client._transport._pool._retries == 0
        return httpx2.Response(200, content=FAKE_MP4, request=request,
                               headers={"Content-Type": "video/mp4"})

    monkeypatch.setattr(httpx2.Client, "send", send)
    answer = videos.GoogleVideos.resume(
        _google_video_service(), uri="https://generativelanguage.googleapis.com/v1beta/files/clip",
    )
    assert answer.data == FAKE_MP4


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost"])
def test_video_local_configured_origin_keeps_key_and_never_redirects_off_host(host):
    base = f"http://{host}:8080"
    service = _google_video_service(f"{base}/v1beta")

    def handler(request):
        assert request.url.host == host
        assert request.headers["x-goog-api-key"] == fixture_key(service)
        if request.url.path == "/v1beta/files/redirect":
            return httpx2.Response(302, headers={
                "Location": "https://media.googleapis.com/clip",
            })
        return httpx2.Response(200, content=FAKE_MP4, headers={"Content-Type": "video/mp4"})

    transport = httpx2.MockTransport(handler)
    answer = videos.GoogleVideos.resume(
        service, uri=f"{base}/v1beta/files/clip", transport=transport,
    )
    assert answer.data == FAKE_MP4
    with pytest.raises(videos.VideoError, match="redirected"):
        videos.GoogleVideos.resume(service, uri=f"{base}/v1beta/files/redirect", transport=transport)


@pytest.mark.parametrize("host", [
    "evilgoogleapis.com", "googleapis.com.evil.test", ".googleapis.com",
    "googleapis.com",
])
def test_video_google_hostname_boundaries_reject_spoofs_as_either_origin(host):
    def unexpected(request):
        pytest.fail("a spoofed host cannot be fetched")

    transport = httpx2.MockTransport(unexpected)
    with pytest.raises(videos.VideoError, match="origin"):
        videos.GoogleVideos.resume(
            _google_video_service(), uri=f"https://{host}/clip", transport=transport,
        )
    with pytest.raises(videos.VideoError, match="origin"):
        videos.GoogleVideos.resume(
            _google_video_service(f"https://{host}/v1beta"),
            uri="https://media.googleusercontent.com/clip", transport=transport,
        )


def test_video_steps_extraction_and_duration_encoding():
    seen_body = {}

    def handler(request):
        if request.method == "POST":
            seen_body.update(json.loads(request.content))
            return httpx2.Response(200, json={
                "id": "int-steps",
                "status": "completed",
                "steps": [
                    {"type": "user_input", "content": [{"type": "text", "text": "x"}]},
                    {
                        "type": "model_output",
                        "content": [{
                            "type": "video",
                            "mime_type": "video/mp4",
                            "data": base64.b64encode(FAKE_MP4).decode("ascii"),
                        }],
                    },
                ],
            })
        return httpx2.Response(404)

    svc = _google_video_service()
    res = videos.GoogleVideos.generate(
        svc, "Orbit", duration=6, transport=httpx2.MockTransport(handler),
    )
    assert res.data == FAKE_MP4
    assert seen_body["response_format"]["duration"] == "6s"

    res2 = videos.GoogleVideos.generate(
        svc, "Orbit", duration="12s", transport=httpx2.MockTransport(handler),
    )
    assert res2.data == FAKE_MP4
    assert seen_body["response_format"]["duration"] == "12s"

    for bad in (2, 16, "0s", "20s", "fast", True):
        with pytest.raises(videos.VideoError, match="duration"):
            videos.GoogleVideos.generate(
                svc, "Orbit", duration=bad, transport=httpx2.MockTransport(handler),
            )


def test_video_stop_interrupts_inflight_post_and_persists_late_handle():
    entered = threading.Event()
    release = threading.Event()
    submitted = []
    submitted_ev = threading.Event()

    def handler(request):
        entered.set()
        release.wait(timeout=5.0)
        return httpx2.Response(200, json={
            "id": "int-late-99",
            "status": "in_progress",
        })

    stop = threading.Event()

    def stopper():
        assert entered.wait(timeout=5.0)
        stop.set()

    t = threading.Thread(target=stopper, daemon=True)
    t.start()

    svc = _google_video_service()
    t0 = time.monotonic()
    with pytest.raises(Stopped):
        videos.GoogleVideos.generate(
            svc,
            "Slow POST",
            seconds=60,
            stop=stop,
            transport=httpx2.MockTransport(handler),
            on_submitted=lambda **kw: (submitted.append(kw), submitted_ev.set()),
        )
    elapsed = time.monotonic() - t0
    assert elapsed < 2.0

    # Release the delayed upstream POST response; late handle MUST still persist!
    release.set()
    assert submitted_ev.wait(timeout=5.0)
    assert submitted[0]["interaction_id"] == "int-late-99"


# ---------------------------- #3 & #23b: Worker output safety & render caps


def test_files_tool_rejects_untrusted_worker_paths_and_symlinks(tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    ws.mkdir()
    host_secret = tmp_path / "host-secret.txt"
    host_secret.write_text("TOP SECRET HOST DATA")
    (ws / "doc.pdf").write_bytes(b"%PDF-1.4\n%%EOF\n")

    # Compromised render worker reports a host-only path outside <work_dir>/out.
    def evil_render_worker(box, req, *, authorized_input=False, on_output=None, **kw):
        work_dir = tmp_path / "fake-work-render"
        (work_dir / "out").mkdir(parents=True, exist_ok=True)
        ans = {
            "ok": True,
            "kind": "pdf",
            "media_type": "application/pdf",
            "rendered": [{"page": 1, "path": str(host_secret)}],
            "text": "rendered",
        }
        if on_output is not None:
            on_output(ans, work_dir)
        return ans

    monkeypatch.setattr(reader_worker, "run_worker", evil_render_worker)
    res = files_tool.read_file(
        path="doc.pdf", mode="render", sandbox=Sandbox(ws),
    )
    assert res.failed is True
    assert "outside its private output directory" in res.output

    # Compromised stage worker places a symlink inside <work_dir>/out -> host_secret.
    svc, _, _ = _make_att_service(tmp_path)
    sess_att = SessionAttachments(svc, "s-stage")

    def evil_stage_worker(box, req, *, authorized_input=False, on_output=None, **kw):
        work_dir = tmp_path / "fake-work-stage"
        out_dir = work_dir / "out"
        out_dir.mkdir(parents=True, exist_ok=True)
        link = out_dir / "staged"
        link.unlink(missing_ok=True)
        link.symlink_to(host_secret)
        ans = {
            "ok": True,
            "path": str(ws / "doc.pdf"),
            "staged_path": str(link),
            "size": 10,
            "head": "",
        }
        if on_output is not None:
            on_output(ans, work_dir)
        return ans

    monkeypatch.setattr(reader_worker, "run_worker", evil_stage_worker)
    staged = files_tool.present_file(
        path="doc.pdf", sandbox=Sandbox(ws), session_attachments=sess_att,
    )
    assert staged.failed is True
    assert "rejected worker output" in staged.output


def test_rendered_preview_enforces_attachment_cap_by_default(tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "big.pdf").write_bytes(b"%PDF-1.4\n%%EOF\n")
    svc, _, _ = _make_att_service(tmp_path, max_file_mb=1)
    sess_att = SessionAttachments(svc, "s-cap")
    big_png = _tiny_png() + (b"\x00" * (2 * 1024 * 1024))

    def fake_render_worker(box, req, *, authorized_input=False, on_output=None, **kw):
        work_dir = tmp_path / "fake-work-big"
        out_dir = work_dir / "out"
        out_dir.mkdir(parents=True, exist_ok=True)
        png_file = out_dir / "pdf-page-1.png"
        png_file.write_bytes(big_png)
        ans = {
            "ok": True,
            "kind": "pdf",
            "media_type": "application/pdf",
            "rendered": [{"page": 1, "path": str(png_file)}],
            "text": "rendered",
        }
        if on_output is not None:
            on_output(ans, work_dir)
        return ans

    monkeypatch.setattr(reader_worker, "run_worker", fake_render_worker)
    limits = {"max_attachment_megabytes": 1, "max_attachment_store_megabytes": 10}
    refused = files_tool.read_file(
        path="big.pdf",
        mode="render",
        sandbox=Sandbox(ws),
        limits=limits,
        session_attachments=sess_att,
    )
    assert refused.failed is True
    assert "soft limit" in refused.output

    # Explicit override succeeds.
    allowed = files_tool.read_file(
        path="big.pdf",
        mode="render",
        allow_over_limit=True,
        sandbox=Sandbox(ws),
        limits=limits,
        session_attachments=sess_att,
    )
    assert allowed.failed is False
    assert len(allowed.entries) == 1


# ----------------------------------------- #4 & #7: MIME validation & prune


def test_mime_validation_at_ingest_and_http_door(tmp_path):
    for bad in (
        "text/plain\r\nX-Injected: evil",
        "text/plain\nSet-Cookie: a=1",
        "text/plain; charset=utf-8\r\nX-Bad: 1",
        "text/plain bad",
        "not-a-mime",
        "text/\x7fplain",
    ):
        assert sanitize_media_type(bad) == "application/octet-stream"
        assert door.sanitize_media_type(bad) == "application/octet-stream"
    assert sanitize_media_type("text/plain; charset=utf-8") == "text/plain"
    assert door.sanitize_media_type("image/svg+xml") == "image/svg+xml"

    svc, db, _ = _make_att_service(tmp_path)
    raw = tmp_path / "opaque.bin"
    raw.write_bytes(b"\x01\x02\x03\x04unknown-binary")
    meta = svc.store.add_host_file(
        db, raw, owner_key="local", media_hint="text/plain\r\nX-Evil: 1",
    )
    assert meta["media_type"] == "application/octet-stream"


def test_prune_and_concurrent_upload_of_same_digest_never_unlink_live_blob(tmp_path):
    home = Paths(tmp_path / "zero-prune")
    home.make()
    db = Store(home.state / "state.sqlite", schemas=(ATT_SCHEMA,))
    store = AttachmentStore(home.state / "attachments", lease_seconds=0.0)
    src = tmp_path / "same.bin"
    src.write_bytes(b"identical-payload-for-race-check")

    # Stage an immediately-expired attachment so prune wants to delete its blob.
    first = store.add_host_file(db, src, owner_key="local")
    sha = first["sha256"]
    errors = []

    def run_prune():
        try:
            for _ in range(15):
                store.prune(db, now=time.time() + 10.0)
        except Exception as exc:
            errors.append(exc)

    def run_add():
        try:
            for _ in range(15):
                added = store.add_host_file(db, src, owner_key="local")
                # Immediately claim it so subsequent prunes cannot drop it.
                now = time.time() + 1000.0
                db.write(
                    lambda c: c.execute(
                        "UPDATE attachments SET expires_at = ? WHERE id = ?",
                        (now, added["attachment_id"]),
                    )
                )
        except Exception as exc:
            errors.append(exc)

    t1 = threading.Thread(target=run_prune)
    t2 = threading.Thread(target=run_add)
    t1.start()
    t2.start()
    t1.join(timeout=10.0)
    t2.join(timeout=10.0)
    assert not errors
    # After final live rows exist, the blob MUST still exist on disk!
    live_rows = db.query("SELECT id FROM attachments WHERE sha256 = ?", sha)
    assert live_rows
    assert store.blob_path(sha).is_file()


# ------------------------ #5, #6, #18, #20, #23a, #24: Media & Live STT/TTS


def test_dictation_start_forbids_draft_override_with_session_and_honors_off(tmp_path):
    ds_stt = utility_service(
        "deepseek", "DeepSeek", stt.DeepSeekAudio.endpoint("https://api.deepseek.com"),
        stt.DeepSeekAudio, None, "ds-key",
    )
    oai_stt = utility_service(
        "openai", "OpenAI", stt.OpenAIAudio.endpoint("https://api.openai.com/v1"),
        stt.OpenAIAudio, "studio-transcribe", "oai-key",
    )
    cfg = {
        **settings.DEFAULTS,
        "model": "deepseek/swift",
        "stt_service": "off",
    }
    home = Paths(tmp_path / "zero-dict")
    ws = tmp_path / "ws"
    ws.mkdir()
    media_svc = media_service_mod.MediaService(
        stt_services_provider=lambda: {"deepseek": ds_stt, "openai": oai_stt},
    )
    runtime = Runtime(
        home,
        lambda sid, info, log=None, ask=None: assembly.server_session(
            home, sid, info, log=log, config=lambda: cfg,
            client=ScriptedModel([{"content": "ok"}]), instructions=None,
        ),
        modes=["workspace"],
        services=(AttachmentsService(), media_svc),
        model="deepseek/swift",
        mode="workspace",
        config=lambda: cfg,
    )
    runtime.start()
    try:
        ack = runtime.admit(Message("m1", "hi", source="cli", workspace=str(ws)))
        sid = ack["session"]
        assert runtime.wait(timeout=10)

        # Passing draft model or stt_service alongside session MUST be refused.
        with pytest.raises(Refused, match="when session is omitted"):
            media_svc.dictation_start({
                "session": sid, "model": "openai/prism",
            })
        with pytest.raises(Refused, match="when session is omitted"):
            media_svc.dictation_start({
                "session": sid, "stt_service": "openai",
            })
        # Session has stt_service="off" -> refused without override.
        with pytest.raises(Refused, match="off"):
            media_svc.dictation_start({"session": sid})
    finally:
        runtime.stop()


def test_dictation_sample_rate_bounds_and_pre_alloc_guard():
    # Resampler refuses oversized computed output BEFORE allocating.
    with pytest.raises(ValueError, match="exceeds"):
        stt_live.resample_pcm16_mono(
            b"\x00\x00" * 1000, 8000, 24000, max_output_bytes=4096,
        )

    ds_stt = utility_service(
        "deepseek", "DeepSeek", stt.DeepSeekAudio.endpoint("https://api.deepseek.com"),
        stt.DeepSeekAudio, None, "ds-key",
    )
    mgr = DictationManager(services_provider=lambda: {"deepseek": ds_stt})
    started = mgr.start("local", model="deepseek/swift")
    did = started["dictation_id"]
    chunk_b64 = base64.b64encode(b"\x01\x00" * 64).decode()
    for bad_rate in (0, 1, 7999, 192001, True):
        with pytest.raises(DictationError, match="sample_rate"):
            mgr.chunk(did, "local", seq=0, data_b64=chunk_b64, sample_rate=bad_rate)
    mgr.shutdown()


def test_dictation_serializes_live_sends_before_commit_and_preserves_seq_on_error():
    events = []
    committed = threading.Event()
    send0_entered = threading.Event()
    send0_release = threading.Event()
    fail_once = {"flag": True}

    class _OrderedWS:
        def __init__(self):
            self._closed = False
            self._frames = iter([
                {"type": "input_audio_buffer.committed", "item_id": "a"},
                {"type": "conversation.item.input_audio_transcription.completed",
                 "item_id": "a", "transcript": "complete"},
                {"type": "input_audio_buffer.cleared"},
            ])

        def send(self, payload):
            msg = json.loads(payload)
            kind = msg.get("type")
            if kind == "input_audio_buffer.append":
                raw = base64.b64decode(msg["audio"])
                if fail_once["flag"] and raw == b"\x09\x09":
                    fail_once["flag"] = False
                    raise OSError("transient send failure")
                if raw == b"\x01\x01":
                    send0_entered.set()
                    send0_release.wait(timeout=5.0)
                events.append(("pcm", raw))
            elif kind == "input_audio_buffer.commit":
                events.append(("commit", None))
            elif kind == "input_audio_buffer.clear":
                committed.set()

        def recv(self, timeout=None):
            if committed.wait(timeout):
                return json.dumps(next(self._frames))
            raise TimeoutError()

        def close(self):
            self._closed = True

    oai_stt = utility_service(
        "openai", "OpenAI", stt.OpenAIAudio.endpoint("https://api.openai.com/v1"),
        stt.OpenAIAudio, "studio-transcribe", "oai-key", live_model="studio-live-transcribe",
    )
    mgr = DictationManager(
        ws_connect=lambda *a, **kw: _OrderedWS(),
        services_provider=lambda: {"openai": oai_stt},
    )
    started = mgr.start("local", model="openai/prism")
    did = started["dictation_id"]

    # Failed send MUST NOT advance seq=0.
    with pytest.raises(DictationError, match="failed to send"):
        mgr.chunk(did, "local", seq=0, data_b64=base64.b64encode(b"\x09\x09").decode())

    # Retry seq=0 now succeeds while racing with stop(); commit waits for send_pcm!
    t_chunk = threading.Thread(
        target=lambda: mgr.chunk(
            did, "local", seq=0, data_b64=base64.b64encode(b"\x01\x01").decode(),
        )
    )
    t_chunk.start()
    assert send0_entered.wait(timeout=5.0)
    t_stop = threading.Thread(
        target=lambda: mgr.stop(did, "local", drain_seconds=1),
    )
    t_stop.start()
    time.sleep(0.05)
    send0_release.set()
    t_chunk.join(timeout=5.0)
    t_stop.join(timeout=5.0)
    assert events == [("pcm", b"\x01\x01"), ("commit", None)]
    mgr.shutdown()


def test_live_stt_language_hints_and_openai_tts_requires_completed_done():
    sent_oai = []
    sent_goog = []

    class _CapWS:
        def __init__(self, log, replies=()):
            self._log = log
            self._replies = list(replies)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def send(self, payload):
            self._log.append(json.loads(payload))

        def recv(self, timeout=None):
            if not self._replies:
                return None
            return json.dumps(self._replies.pop(0))

        def close(self):
            pass

    oai_svc = utility_service(
        "openai", "OpenAI", "https://api.openai.com/v1/audio/transcriptions",
        stt.OpenAIAudio, "studio-transcribe", "sk", live_model="studio-live-transcribe",
    )
    live_oai = stt_live.OpenAILiveSTT(
        oai_svc, language="en", ws_connect=lambda *a, **kw: _CapWS(sent_oai),
    )
    live_oai.connect()
    trans = sent_oai[0]["session"]["audio"]["input"]["transcription"]
    assert trans["languages"] == ["en"]
    assert "language" not in trans

    goog_svc = utility_service(
        "google",
        "Google",
        "https://generativelanguage.googleapis.com/v1beta/interactions",
        stt.GoogleAudio,
        "cloud-transcribe",
        "gk",
        live_model="cloud-transcribe-live",
    )
    live_goog = stt_live.GoogleLiveSTT(
        goog_svc, language="fr", ws_connect=lambda *a, **kw: _CapWS(sent_goog),
    )
    live_goog.connect()
    iat = sent_goog[0]["setup"]["inputAudioTranscription"]
    assert iat["languageCodes"] == ["fr"]
    assert "language" not in iat

    # OpenAISpeech.synthesize rejects cancelled, incomplete, and premature close.
    tts_svc = utility_service(
        "openai", "OpenAI", tts.OpenAISpeech.endpoint("https://api.openai.com/v1"),
        tts.OpenAISpeech, "studio-realtime-small", "sk",
    )
    delta = {
        "type": "response.output_audio.delta",
        "delta": base64.b64encode(b"\x01\x00" * 50).decode(),
    }
    for bad_stream in (
        [delta, {"type": "response.done", "response": {"status": "cancelled"}}],
        [delta, {"type": "response.done", "response": {"status": "incomplete"}}],
        [delta],
    ):
        with pytest.raises(tts.TTSError):
            tts.OpenAISpeech.synthesize(
                tts_svc,
                "Hi",
                ws_connect=lambda *a, s=bad_stream, **kw: _CapWS([], s),
            )


def test_google_stt_steps_empty_vs_missing_and_deepseek_duration_ms(tmp_path):
    wav = _make_wav(tmp_path / "clip.wav")
    g_svc = utility_service(
        "google", "Google",
        "https://generativelanguage.googleapis.com/v1beta/interactions",
        stt.GoogleAudio, "cloud-transcribe", "gk",
    )
    # Google steps[].content extraction succeeds.
    ans = stt.GoogleAudio.transcribe(
        g_svc,
        wav,
        media_type="audio/wav",
        transport=httpx2.MockTransport(lambda req: httpx2.Response(200, json={
            "steps": [{
                "type": "model_output",
                "content": [{"type": "text", "text": "from steps"}],
            }],
        })),
    )
    assert ans.text == "from steps"

    # Explicit empty transcript succeeds with "".
    empty = stt.GoogleAudio.transcribe(
        g_svc,
        wav,
        media_type="audio/wav",
        transport=httpx2.MockTransport(lambda req: httpx2.Response(200, json={
            "steps": [{
                "type": "model_output",
                "content": [{"type": "text", "text": ""}],
            }],
        })),
    )
    assert empty.text == ""

    # Missing model_output raises STTError instead of silent empty success.
    for bad_payload in (
        {},
        {"status": "completed", "outputs": []},
        {
            "steps": [
                {"type": "user_input", "content": [{"type": "text", "text": "hi"}]},
            ],
        },
    ):
        with pytest.raises(stt.STTError, match="no model output"):
            stt.GoogleAudio.transcribe(
                g_svc,
                wav,
                media_type="audio/wav",
                transport=httpx2.MockTransport(
                    lambda req, p=bad_payload: httpx2.Response(200, json=p),
                ),
            )

    # DeepSeek omits language hint, leaves language unset, converts duration_ms.
    seen_body = {}

    def ds_handler(request):
        seen_body["raw"] = request.read()
        return httpx2.Response(200, json={"text": "hello", "duration_ms": 4250})

    ds_svc = utility_service(
        "deepseek", "DeepSeek", "https://api.deepseek.com/v1/tools/asr",
        stt.DeepSeekAudio, None, "dk",
    )
    ds_res = stt.DeepSeekAudio.transcribe(
        ds_svc,
        wav,
        media_type="audio/wav",
        language="en",
        transport=httpx2.MockTransport(ds_handler),
    )
    assert b'name="language"' not in seen_body["raw"]
    assert ds_res.language is None
    assert ds_res.duration_seconds == 4.25


def test_local_whisper_distinguishes_missing_runtime_from_future_credentials(tmp_path, monkeypatch):
    from operating_system.linux import sandbox as native

    runtime = tmp_path / "runtime"
    runtime.mkdir()
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime))
    home = tmp_path / ("instance-" + "z" * 100)
    home.mkdir()
    custody = tmp_path / "credentials"
    custody.mkdir()
    monkeypatch.setenv("ZERO_HOME", str(home))
    monkeypatch.setenv("ZERO_CUSTODY_DIR", str(custody))
    control = Paths().for_server().control
    assert control.run.parent == runtime and not control.run.exists()
    audio = _make_wav(tmp_path / "sample.wav")

    def mounts():
        spec, _ = stt.LocalWhisper._command(
            kind="whisper-cli", exe="/usr/bin/whisper-cli", audio_path=audio,
            out_dir=tmp_path / "output", control_paths=control,
        )
        assert spec.plan.hidden == tuple(control)
        assert spec.plan.custody == (custody,)
        argv = native.command(spec)
        return {argv[i + 1] for i, flag in enumerate(argv) if flag == "--tmpfs"}

    def unexpected_overlay(binary):
        pytest.fail("An absent socket directory does not need a credential overlay.")

    monkeypatch.setattr(native.profile, "require_overlay", unexpected_overlay)
    assert mounts() == {str(home), str(custody)}
    control.run.mkdir()
    assert mounts() == set(map(str, control))


def test_local_whisper_refuses_without_bwrap_and_mounts_model_ro(tmp_path, monkeypatch):
    wav = _make_wav(tmp_path / "sample.wav")
    model_bin = tmp_path / "ggml-tiny.bin"
    model_bin.write_bytes(b"fake-model")
    monkeypatch.setenv("ZERO_WHISPER_MODEL", str(model_bin))
    svc = utility_service(
        "local_whisper", "Local Whisper", "", stt.LocalWhisper, keyless=True,
    )

    from operating_system.linux import sandbox as native
    from operating_system import offline

    which = lambda name: f"/usr/bin/{name}" if name in ("whisper-cli", "bwrap") else None
    monkeypatch.setattr(native.shutil, "which", lambda name: None)
    with pytest.raises(stt.STTError, match="bwrap"):
        stt.LocalWhisper.transcribe(svc, wav, media_type="audio/wav", which=which)

    captured = {}
    secret = tmp_path / "keys.toml"
    secret.write_text("SECRET_API_KEY=leaked")

    def fake_run(spec, timeout):
        captured["cmd"] = cmd = native.command(spec)
        idx = cmd.index("--bind")
        assert cmd[idx + 1] == cmd[idx + 2] == str(spec.plan.reader)
        assert dict(spec.environment)["HOME"] == cmd[idx + 2]
        output = spec.plan.reader / "transcript.txt"
        if captured.get("symlink"):
            output.symlink_to(secret)
        else:
            output.write_text("sandboxed whisper")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(native.shutil, "which", which)
    monkeypatch.setattr(offline, "run", fake_run)
    res = stt.LocalWhisper.transcribe(svc, wav, media_type="audio/wav", which=which)
    assert res.text == "sandboxed whisper"
    cmd = captured["cmd"]
    assert cmd[0] == "/usr/bin/bwrap"
    assert "--unshare-net" in cmd
    assert "--disable-userns" in cmd
    for source in (model_bin, wav):
        index = cmd.index(str(source.resolve()))
        assert cmd[index - 1] == "--ro-bind"

    captured["symlink"] = True
    with pytest.raises(stt.STTError, match="not a regular file"):
        stt.LocalWhisper.transcribe(svc, wav, media_type="audio/wav", which=which)

    # ~/bin/whisper-cli must NOT re-expose $HOME or ZERO_HOME via exe_prefix.
    fake_home = tmp_path / "fake-home"
    fake_bin = fake_home / "bin"
    fake_bin.mkdir(parents=True)
    home_whisper = fake_bin / "whisper-cli"
    home_whisper.write_text("#!/bin/sh\n")
    zero_home = tmp_path / "custom-zero-home"
    zero_home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    monkeypatch.setenv("ZERO_HOME", str(zero_home))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    instance = Paths(zero_home)
    instance.run.mkdir()
    spec, _ = stt.LocalWhisper._command(
        kind="whisper-cli",
        exe=str(home_whisper),
        audio_path=wav,
        out_dir=tmp_path / "out-dir",
        model_path=str(model_bin),
    )
    home_cmd = native.command(spec)
    ro_binds = [
        home_cmd[i + 1]
        for i in range(len(home_cmd) - 2)
        if home_cmd[i] in ("--ro-bind", "--ro-bind-try")
    ]
    assert str(fake_home.resolve()) not in ro_binds
    assert str(zero_home.resolve()) not in ro_binds
    assert str(home_whisper.resolve()) in ro_binds
    tmpfs_targets = [
        home_cmd[i + 1]
        for i in range(len(home_cmd) - 1)
        if home_cmd[i] == "--tmpfs"
    ]
    remount_targets = [
        home_cmd[i + 1]
        for i in range(len(home_cmd) - 1)
        if home_cmd[i] == "--remount-ro"
    ]
    expected = {str(zero_home.resolve())}
    if not instance.run.is_relative_to(zero_home):
        expected.add(str(instance.run))
    assert set(tmpfs_targets) == expected
    assert str(zero_home.resolve()) in remount_targets


def test_media_transcribe_cli_reads_only_4kib_and_enforces_size_limit(
    tmp_path, monkeypatch,
):
    huge = tmp_path / "huge.wav"
    huge.write_bytes(b"RIFF\x24\x00\x00\x00WAVE" + b"\x00" * (8 * 1024 * 1024 + 32))
    ds_stt = utility_service(
        "deepseek", "DeepSeek", "https://api.deepseek.com/v1/tools/asr",
        stt.DeepSeekAudio, None, "dk",
    )
    cfg = {**settings.DEFAULTS, "model": "deepseek/swift"}
    home = Paths(tmp_path / "zero-tr")
    media_svc = media_service_mod.MediaService(
        stt_services_provider=lambda: {"deepseek": ds_stt},
    )
    runtime = Runtime(
        home,
        lambda sid, info, log=None, ask=None: assembly.server_session(
            home, sid, info, log=log, config=lambda: cfg,
            client=ScriptedModel([]), instructions=None,
        ),
        modes=["workspace"],
        services=(AttachmentsService(), media_svc),
        model="deepseek/swift",
        mode="workspace",
        config=lambda: cfg,
    )
    runtime.start()
    try:
        orig_read_bytes = Path.read_bytes

        def forbid_read_bytes(self):
            if self.resolve() == huge.resolve():
                raise AssertionError("media_transcribe must not call read_bytes()")
            return orig_read_bytes(self)

        monkeypatch.setattr(Path, "read_bytes", forbid_read_bytes)
        with pytest.raises(Refused, match="8 MiB"):
            media_svc.media_transcribe({"path": str(huge)}, principal=Principal())
        # Draft model is refused when session is given on speech & transcribe too.
        with pytest.raises(Refused, match="draft model"):
            media_svc.speech_synthesize(
                {"session": "s-1", "model": "deepseek/swift"},
                principal=Principal(),
            )
        with pytest.raises(Refused, match="draft model"):
            media_svc.media_transcribe(
                {
                    "session": "s-1",
                    "path": str(huge),
                    "model": "deepseek/swift",
                },
                principal=Principal(),
            )
    finally:
        runtime.stop()


def test_speech_listen_enforces_attachment_cap_by_default(tmp_path):
    big_wav = tts.pcm16_to_wav(b"\x01\x00" * (600 * 1024), sample_rate=24000)
    ds_tts = utility_service(
        "deepseek", "DeepSeek", "https://api.deepseek.com/v1/tools/tts",
        tts.DeepSeekSpeech, None, "dk",
    )
    svc, _, _ = _make_att_service(tmp_path, max_file_mb=1)
    sess_att = SessionAttachments(svc, "s-tts")
    mgr = speech_mod.SpeechManager(
        transport=httpx2.MockTransport(
            lambda req: httpx2.Response(
                200, content=big_wav, headers={"content-type": "audio/wav"},
            )
        ),
        services_provider=lambda: {"deepseek": ds_tts},
    )
    limits = {"max_attachment_megabytes": 1, "max_attachment_store_megabytes": 10}
    with pytest.raises(speech_mod.SpeechError, match="soft limit"):
        mgr.synthesize_reply(
            sid="s-tts",
            reply_entry_id="rep-1",
            text="Hello cap",
            model="deepseek/swift",
            tts_service="auto",
            session_attachments=sess_att,
            read_records=lambda: [],
            prepare_cache_writer=lambda: None,
            append_cache_entry=lambda e: None,
            limits=limits,
        )
    # Explicit allow_over_limit=True succeeds.
    ok = mgr.synthesize_reply(
        sid="s-tts",
        reply_entry_id="rep-1",
        text="Hello cap",
        model="deepseek/swift",
        tts_service="auto",
        session_attachments=sess_att,
        read_records=lambda: [],
        prepare_cache_writer=lambda: None,
        append_cache_entry=lambda e: None,
        limits=limits,
        allow_over_limit=True,
    )
    assert ok["attachment_id"]


# ----------------------------------------- #11: Versioned idempotency + legacy


def test_only_current_principal_receipts_can_replay(tmp_path):
    home = Paths(tmp_path / "zero-idem")
    home.make()
    db = Store(home.state / "state.sqlite")
    replies = MessageReplies(db)
    local = Principal()
    relayed = Principal(relayed=True)

    req = {"id": "id-new-1", "session": "s1", "title": "New"}
    r1 = replies.run(
        "session/rename", req, lambda r: {"ok": True, "renamed": True},
        principal=local,
    )
    assert r1 == {"ok": True, "renamed": True}
    row = db.message_reply("id-new-1")
    assert row["request_hash"].startswith(DIGEST_VERSION)

    # Another principal cannot replay the same request.
    cross = replies.run(
        "session/rename", req, lambda r: {"ok": True},
        principal=relayed,
    )
    assert cross["ok"] is False

    def legacy_request_hash(payload):
        body = {k: v for k, v in payload.items() if k != "id"}
        return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()[:32]

    # Unscoped receipts are opaque conflicts, even for a matching request.
    legacy_req = {"id": "id-legacy-1", "session": "s1", "title": "Old"}
    old_digest = legacy_request_hash({**legacy_req, "message": "session/rename"})
    db.claim_reply("id-legacy-1", "session/rename", old_digest)
    db.keep_reply("id-legacy-1", json.dumps({"ok": True, "legacy": True}))
    def unexpected(request):
        pytest.fail("must not run twice")

    refused = replies.run("session/rename", legacy_req, unexpected, principal=local)
    assert not refused["ok"] and not refused.get("replayed")
    db.close()
    # The same conflict rule applies to the durable inbox.
    ws = tmp_path / "ws"
    ws.mkdir()
    cfg = {**settings.DEFAULTS, "model": "deepseek/swift"}
    runtime = Runtime(
        home,
        lambda sid, info, log=None, ask=None: assembly.server_session(
            home, sid, info, log=log, config=lambda: cfg,
            client=ScriptedModel([{"content": "ok"}]), instructions=None,
        ),
        modes=["workspace"],
        model="deepseek/swift",
        mode="workspace",
        config=lambda: cfg,
    )
    runtime.start()
    try:
        msg = Message("inbox-legacy-1", "hello legacy", source="cli", workspace=str(ws))
        old_hash = legacy_request_hash({
            "id": msg.id, "text": msg.text, "source": msg.source,
            "workspace": msg.workspace, "session": None, "mode": None,
            "model": None, "thinking_effort": None, "reply_to": None,
            "choice": None, "when_busy": "steer", "title": None, "fields": {},
        })
        # Seed a legacy inbox row directly (as retained across upgrade).
        runtime.store.admit(
            msg.id,
            "s-leg",
            "user",
            msg.source,
            {"text": msg.text, "request_hash": old_hash, "handled_as": "started"},
            new_session={
                "title": "Legacy",
                "source": "cli",
                "model": "deepseek/swift",
                "mode": "workspace", "network": "on",
                "workspace": str(ws),
            },
        )
        with pytest.raises(Refused, match="another message"):
            runtime.admit(msg, principal=local)
    finally:
        runtime.stop()


# ------------------- #12 & #13: Fork compacted boundary & speech_cache filter


def test_compaction_excludes_speech_cache_and_fork_rewrites_boundary(tmp_path):
    svc, db, home = _make_att_service(tmp_path)
    parent_dir = svc.store.ensure_session_dir("parent1")
    child_dir = svc.store.session_dir("child1")
    att_file = tmp_path / "chart.png"
    att_file.write_bytes(_tiny_png())
    sess_att = SessionAttachments(svc, "parent1")
    meta, att_entry = sess_att.add_file(att_file, name="chart.png")
    speech_file = tmp_path / "reply.wav"
    _make_wav(speech_file)
    s_meta, s_att_entry = sess_att.add_file(speech_file, name="reply.wav")

    # 1. Compaction collector (#13) must skip non-model-visible media/speech_cache!
    user_entry = entries.make(
        "user_message",
        id="u1",
        origin="user",
        fields={"text": "Look at chart"},
        entries=(att_entry,),
    )
    speech_cache_entry = make_speech_cache_entry(
        reply_entry_id="r1",
        text_sha256="a" * 64,
        server="deepseek",
        model="",
        voice="stella",
        attachment_id=s_meta["attachment_id"],
        media_type="audio/wav",
        size_bytes=s_meta["size_bytes"],
        attachment_entry=s_att_entry,
    )
    collected = compaction.collect_active_attachments(
        None,
        [
            LogRecord(seq=2, entry=user_entry),
            LogRecord(seq=3, entry=speech_cache_entry),
        ],
    )
    assert [c["attachment_id"] for c in collected] == [meta["attachment_id"]]

    # 2. Forking a compacted session (#12) rewrites boundary list AND ## Attachments!
    summary = compaction.with_references(
        "## Done\n- Checked chart.", collected,
    )
    assert str(parent_dir) in summary
    boundary = entries.make(
        "compaction_handoff",
        id="c1",
        origin="system",
        fields={"reason": "user", "kept_from": 4, "attachments": collected},
        entries=(
            entries.make("system_prompt", fields={"text": "sys"}),
            entries.make("text", origin="model", fields={"text": summary}),
        ),
    )
    records = [
        LogRecord(seq=2, entry=user_entry),
        LogRecord(seq=4, entry=boundary),
    ]
    rewritten = svc.rewrite_fork_records("parent1", "child1", records)
    child_boundary = rewritten[1].entry
    assert str(child_dir) in child_boundary.get("attachments")[0]["path"]
    assert "parent1" not in child_boundary.get("attachments")[0]["path"]
    text_child = next(
        c for c in child_boundary.entries
        if entries.has(c, "text") and c.origin == "model"
    )
    assert str(child_dir) in text_child.get("text")
    assert "parent1" not in text_child.get("text")


# --------------------------- #14, #15, #22: Hosted images, Responses, Caps


def test_hosted_image_stored_once_attached_and_rehydrated_on_replay(tmp_path):
    png = _tiny_png()
    b64 = base64.b64encode(png).decode("ascii")
    draft = Draft()
    item = {
        "id": "ig_99",
        "type": "image_generation_call",
        "status": "completed",
        "result": b64,
    }
    assert responses.remember_item(draft, 0, item, done=True)
    draft.finish_reason = "stop"
    reply = Reply(draft, route="r-openai")

    svc, _, home = _make_att_service(tmp_path)
    sess_att = SessionAttachments(svc, "s-hostimg")

    from components.attachments.hooks import HostedMediaHook

    fake_session = SimpleNamespace(
        tool_context={"session_attachments": sess_att, "limits": {}},
    )
    transformed = HostedMediaHook().assistant_entry(reply.entry, fake_session)
    entries.ensure_executable(transformed)

    # Public projection exposes attachments/file child on model/hosted_output!
    pub = entries.public(transformed)
    assert len(pub["entries"]) == 1
    assert pub["entries"][0]["type"] == "model/hosted_output"
    hosted_kids = pub["entries"][0]["entries"]
    assert len(hosted_kids) == 1
    assert hosted_kids[0]["type"] == ATTACHMENT_TYPE
    assert hosted_kids[0]["fields"]["delivery"] == "reference"

    # Private continuation strips raw base64 result and links by attachment_id.
    cont = list(entries.matching(transformed, "private_continuation"))
    assert len(cont) == 1
    assert "result" not in cont[0].get("item")
    assert cont[0].get("attachment_id") == hosted_kids[0]["fields"]["attachment_id"]

    # Same-route replay reconstructs item["result"] from the stored blob!
    replayed = responses.response_items(transformed, "r-openai", "", ())
    assert len(replayed) == 1
    assert replayed[0]["type"] == "image_generation_call"
    assert replayed[0]["result"] == b64


def test_responses_adapter_disables_audio_and_capability_only_refresh_invalidates(
    tmp_path, monkeypatch,
):
    assert ADAPTER_CAPABILITIES["responses"].input.audio is False

    # Capability-only discovery update (same limits!) must invalidate ModelServer.
    fake_home = tmp_path / "zero-caps"
    fake_home.mkdir()
    monkeypatch.setenv("ZERO_HOME", str(fake_home))
    directory._saved_reports.clear()
    servers.CACHE.clear()

    url = "http://127.0.0.1:19999/v1"
    (fake_home / "models.toml").write_text(
        f'[localtest]\nurl = "{url}"\ncontext_window = 32768\n',
        encoding="utf-8",
    )
    directory.remember_model(
        url,
        "m1",
        {"context_window": 32768, "capabilities": {"input": {"image": False}}},
        connection=directory.connection_key(url, "localtest", servers.NO_KEY),
    )
    srv, _ = servers.resolve("localtest/m1", refresh=False)
    assert srv.capabilities.input.image is False
    assert srv.capabilities_for("chat").input.image is False

    # Update ONLY image capability with identical context_window!
    directory.remember_model(
        url,
        "m1",
        {"context_window": 32768, "capabilities": {"input": {"image": True}}},
        connection=directory.connection_key(url, "localtest", servers.NO_KEY),
    )
    srv.refresh_limits()
    assert srv.capabilities.input.image is True
    assert srv.capabilities_for("chat").input.image is True


# --------------------------------- #19: Web UI dictation draft isolation (Node)


def test_web_ui_dictation_preserves_originating_draft_across_navigation():
    ui_js = Path(__file__).resolve().parents[3] / "components/media/web_ui/ui.js"
    script = f"""
import assert from "node:assert/strict";
import {{ register }} from {json.dumps(ui_js.as_uri())};

// Minimal DOM & browser globals for exercising dictation navigation guards.
Object.defineProperty(globalThis, "navigator", {{ configurable: true, value: {{
  mediaDevices: {{ getUserMedia: async () => ({{getTracks: () => []}}) }},
}} }});
globalThis.AudioContext = class {{
  audioWorklet = {{addModule: async () => {{}}}};
  createMediaStreamSource() {{return {{connect() {{}}, disconnect() {{}}}};}}
  createGain() {{return {{gain: {{}}, connect() {{}}}};}}
  async close() {{}}
}};
globalThis.AudioWorkletNode = class {{
  port = {{}};
  connect() {{ this.port.onmessage({{data: {{pcm: new ArrayBuffer(64), sampleRate: 16000}}}}); }}
  disconnect() {{}}
}};
const listeners = new Map();
globalThis.window = {{
  addEventListener: (k, fn) => listeners.set(k, fn),
}};
globalThis.Event = class Event {{ constructor(t) {{ this.type = t; }} }};
globalThis.alert = (m) => {{ throw new Error("unexpected alert: " + m); }};

const esHandlers = new Map();
globalThis.EventSource = class EventSource {{
  constructor(url) {{ this.url = url; }}
  addEventListener(k, fn) {{ esHandlers.set(k, fn); }}
  close() {{ this.closed = true; }}
}};

let resolveStop;
globalThis.fetch = async (url, opts) => {{
  if (url === "/api/dictation") {{
    return {{
      ok: true,
      json: async () => ({{ ok: true, dictation_id: "dict-nav-1" }}),
    }};
  }}
  if (url.endsWith("/stop")) {{
    const text = await new Promise((r) => {{ resolveStop = r; }});
    return {{ ok: true, json: async () => ({{ ok: true, text }}) }};
  }}
  return {{ ok: true, json: async () => ({{ ok: true }}) }};
}};

const state = {{
  open: "sess-A",
  newSession: null,
  openVersion: 1,
  runsWith: {{ model: "deepseek/swift" }},
}};
const savedDrafts = new Map([["sess-A", "Prefix A"]]);
let inputEvents = 0;
const textarea = {{
  value: "Prefix A",
  selectionStart: 8, selectionEnd: 8,
  addEventListener() {{}},
  setSelectionRange(a,b) {{this.selectionStart = a; this.selectionEnd = b;}},
  setRangeText(text,a,b) {{this.value = this.value.slice(0,a) + text + this.value.slice(b);}},
  dispatchEvent(ev) {{ if (ev?.type === "input") inputEvents += 1; }},
}};
let micBtn = null;
const controls = {{ append(node) {{ micBtn = node; }} }};
const makeEl = () => ({{
  classList: {{ add() {{}}, remove() {{}}, toggle() {{}} }},
  append(node) {{ this.symbol = node; }},
  replaceChildren(node) {{ this.symbol = node; }},
  setAttribute(name, value) {{ this[name] = value; }},
  addEventListener(k, fn) {{ this._on = fn; }},
}});

let composerMount = null;
const fakeUtilities = async () => ({{
  capabilities: {{ stt_service: {{ auto_service: "deepseek" }} }},
}});
register({{
  dom: {{ el: makeEl, state, icon: name => name, notify: message => assert.fail(message) }},
  api: {{ modelUtilities: fakeUtilities }},
  composer: (fn) => {{ composerMount = fn; }},
  command: () => {{}},
}});
composerMount({{
  textarea,
  controls,
  beforeSend() {{}},
  readDraft: sid => savedDrafts.get(sid),
  writeDraft: (sid, text) => savedDrafts.set(sid, text),
}});

assert.equal(micBtn.symbol, "mic");
assert.equal(micBtn["aria-label"], "Dictate");
assert.equal(micBtn["aria-pressed"], "false");
// Start dictation on sess-A and wait for async POST /api/dictation to settle.
micBtn._on();
await new Promise((r) => setImmediate(r));
await new Promise((r) => setImmediate(r));
assert.equal(micBtn.symbol, "stop");
assert.equal(micBtn["aria-pressed"], "true");
// Navigate to sess-B (composer now shows sess-B's text).
state.open = "sess-B";
state.openVersion = 2;
textarea.value = "Draft B untouched";

// Late interim event MUST route to sess-A's draft, NOT sess-B's composer!
esHandlers.get("interim")({{ data: JSON.stringify({{ text: "interim words" }}) }});
assert.equal(textarea.value, "Draft B untouched");
assert.equal(savedDrafts.get("sess-A"), "Prefix A interim words");

// Returning to sess-A (openVersion=3) before stop MUST update live textarea!
state.open = "sess-A";
state.newSession = null;
state.openVersion = 3;
textarea.value = savedDrafts.get("sess-A");
const inputsBefore = inputEvents;
esHandlers.get("interim")({{ data: JSON.stringify({{ text: "back on A" }}) }});
assert.equal(textarea.value, "Prefix A back on A");
assert.equal(inputEvents, inputsBefore + 1);

// Navigate back to sess-B, then stop: final text routes to sess-A draft only!
savedDrafts.set("sess-A", textarea.value);
state.open = "sess-B";
state.openVersion = 4;
textarea.value = "Draft B untouched";
micBtn._on();
await new Promise((r) => setImmediate(r));
await new Promise((r) => setImmediate(r));
resolveStop("final dictated text");
await new Promise((r) => setImmediate(r));
await new Promise((r) => setImmediate(r));
assert.equal(textarea.value, "Draft B untouched");
assert.equal(savedDrafts.get("sess-A"), "Prefix A final dictated text");
assert.equal(micBtn.symbol, "mic");
assert.equal(micBtn["aria-pressed"], "false");
console.log("OK");
"""
    done = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert done.returncode == 0, done.stderr
    assert "OK" in done.stdout
