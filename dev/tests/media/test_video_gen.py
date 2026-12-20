"""Offline tests for VIDEO_APIS (Google Omni), undeclared OpenAI video_api,
pre-submit durable claiming, no double-POST on retry, and stop-wait semantics."""

import base64
import json
import socket
import threading
import time

import httpx2
import pytest
from credential_fixtures import utility_service

from components.media import tools as media_tools, transcribe
from components.model import servers
from components.model.apis import VIDEO_APIS
from components.model.apis.videos import GoogleVideos, VideoError
from components.model.apis import videos
from components.permissions.approval import crossing_of
from core.control import Stopped


FAKE_MP4 = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + (b"\x00" * 64)
GOOGLE_BASE = "https://generativelanguage.googleapis.com/v1beta"
FILE_URL = f"{GOOGLE_BASE}/files/fixture"
DOWNLOAD_URL = f"{FILE_URL}:download?alt=media"
OTHER_DOWNLOAD_URL = f"{GOOGLE_BASE}/files/active:download?alt=media"
VIDEO_KEY = "fixture-video-key"


def video_service(base=GOOGLE_BASE):
    return utility_service(
        "google", "Google Gemini", GoogleVideos.endpoint(base), GoogleVideos,
        model="cloud-omni", key=VIDEO_KEY,
    )


def complete_video(**video):
    return {
        "status": "completed",
        "id": "v1_fixture",
        "steps": [
            {"type": "thought", "signature": "fixture-signature"},
            {"type": "model_output", "content": [
                {"type": "video", "mime_type": "video/mp4", **video},
            ]},
        ],
    }


def test_video_registry_and_openai_video_api_undeclared(discovered):
    assert set(VIDEO_APIS) == {"google_videos"}
    cat = servers.catalog()
    assert "video_api" not in cat["openai"]
    assert "video_model" not in cat["openai"]
    assert cat["google"]["video_api"] == "google_videos"
    assert "video_model" not in cat["google"]
    assert servers.utility_table()["google"]["video_model"] == "cloud-omni"


def test_google_videos_polls_uri_delivery_and_downloads():
    seen = []

    def handler(request):
        seen.append((request.method, str(request.url)))
        if request.method == "POST":
            body = json.loads(request.content)
            assert body["model"] == "cloud-omni"
            assert body["store"] is True
            assert body["response_format"]["type"] == "video"
            assert body["response_format"]["delivery"] == "uri"
            assert body["response_format"]["resolution"] == "720p"
            return httpx2.Response(200, json={
                "id": "int-vid-1",
                "status": "in_progress",
            })
        if request.url.path.endswith("/interactions/int-vid-1"):
            return httpx2.Response(200, json={
                "id": "int-vid-1",
                "status": "completed",
                "outputs": [{
                    "type": "video",
                    "mime_type": "video/mp4",
                    "uri": (
                        "https://generativelanguage.googleapis.com"
                        "/v1beta/files/clip-1"
                    ),
                }],
            })
        if request.url.path.endswith("/files/clip-1"):
            return httpx2.Response(
                200, content=FAKE_MP4, headers={"content-type": "video/mp4"},
            )
        return httpx2.Response(404)

    svc = utility_service(
        "google",
        "Google Gemini",
        GoogleVideos.endpoint("https://generativelanguage.googleapis.com/v1beta"),
        GoogleVideos,
        model="cloud-omni",
        key="g-vid",
    )
    submitted = []
    res = GoogleVideos.generate(
        svc,
        "A slow pan over mountains",
        resolution="720p",
        duration=4,
        aspect_ratio="16:9",
        poll_interval=0.01,
        transport=httpx2.MockTransport(handler),
        on_submitted=lambda **kw: submitted.append(kw),
    )
    assert res.data == FAKE_MP4
    assert res.media_type == "video/mp4"
    assert res.interaction_id == "int-vid-1"
    assert res.uri.endswith("/files/clip-1")
    assert submitted[0]["interaction_id"] == "int-vid-1"
    assert len([m for m, _ in seen if m == "POST"]) == 1


@pytest.mark.parametrize("delivery", ["base64", None])
def test_google_videos_inline_delivery_does_not_store(delivery):
    def handler(request):
        body = json.loads(request.content)
        assert request.method == "POST"
        assert body["store"] is False
        assert body["response_format"].get("delivery") == delivery
        return httpx2.Response(200, json=complete_video(
            data=base64.b64encode(FAKE_MP4).decode(),
        ))

    result = GoogleVideos.generate(
        video_service(), "Orbit", delivery=delivery,
        transport=httpx2.MockTransport(handler),
    )
    assert result.data == FAKE_MP4 and result.uri is None


@pytest.mark.parametrize("active_download_uri", [None, OTHER_DOWNLOAD_URL])
def test_google_videos_retrieves_the_verified_files_api_shape(
    active_download_uri, monkeypatch,
):
    def unexpected_dns(*args, **kwargs):
        pytest.fail("a MockTransport must neither resolve DNS nor open a socket")

    monkeypatch.setattr(socket, "getaddrinfo", unexpected_dns)
    seen = []
    timeouts = []
    download_url = active_download_uri or DOWNLOAD_URL
    states = iter([
        {"state": "PROCESSING", "source": "GENERATED", "downloadUri": DOWNLOAD_URL},
        {"state": "STATE_UNSPECIFIED"},
        {"state": "ACTIVE", "videoMetadata": {"videoDuration": "3s"},
         "sizeBytes": "1143769"},
    ])

    def handler(request):
        url = str(request.url)
        seen.append((request.method, url, request.headers.get("x-goog-api-key")))
        timeouts.append(request.extensions["timeout"]["read"])
        if request.method == "POST":
            body = json.loads(request.content)
            assert body["store"] is True
            assert body["response_format"] == {
                "type": "video", "resolution": "360p", "duration": "3s",
                "aspect_ratio": "16:9", "delivery": "uri",
            }
            return httpx2.Response(200, json=complete_video(uri=DOWNLOAD_URL))
        if url == FILE_URL:
            payload = next(states)
            if payload["state"] == "ACTIVE" and active_download_uri:
                payload["downloadUri"] = active_download_uri
            return httpx2.Response(200, json=payload)
        assert url == download_url
        return httpx2.Response(
            200, content=FAKE_MP4, headers={"content-type": "application/octet-stream"},
        )

    result = GoogleVideos.generate(
        video_service(), "Orbit", resolution="360p", duration=3, aspect_ratio="16:9",
        transport=httpx2.MockTransport(handler), poll_interval=0,
    )
    assert result.data == FAKE_MP4
    assert result.media_type == "video/mp4" and result.filename == "generated-video.mp4"
    assert result.interaction_id == "v1_fixture"
    assert result.uri == DOWNLOAD_URL.split("?")[0]
    assert seen == [
        ("POST", f"{GOOGLE_BASE}/interactions", VIDEO_KEY),
        *([("GET", FILE_URL, VIDEO_KEY)] * 3),
        ("GET", download_url, VIDEO_KEY),
    ]
    assert all(before > after for before, after in zip(timeouts, timeouts[1:]))


@pytest.mark.parametrize(
    "uri",
    ["files/fixture:download?alt=media", "/v1beta/files/fixture:download?alt=media"],
)
def test_video_uri_only_resume_normalizes_files_and_falls_back_once_on_404(uri):
    requested = []

    def handler(request):
        requested.append(str(request.url))
        assert request.method == "GET"
        if str(request.url) == FILE_URL:
            return httpx2.Response(404)
        assert str(request.url) == DOWNLOAD_URL
        return httpx2.Response(200, content=FAKE_MP4)

    result = GoogleVideos.resume(
        video_service(), uri=uri, transport=httpx2.MockTransport(handler),
    )
    assert result.data == FAKE_MP4
    assert requested == [FILE_URL, DOWNLOAD_URL]


def test_video_missing_file_without_a_distinct_download_uri_is_requested_once():
    requested = []

    def handler(request):
        requested.append(str(request.url))
        return httpx2.Response(404, json={"error": "File no longer available."})

    with pytest.raises(VideoError) as error:
        GoogleVideos.resume(
            video_service(), uri=FILE_URL, transport=httpx2.MockTransport(handler),
        )
    assert error.value.status_code == 404
    assert str(error.value) == "HTTP 404 (Not Found). File no longer available."
    assert requested == [FILE_URL]


def test_video_interaction_only_resume_accepts_inline_data_without_posting():
    def handler(request):
        assert request.method == "GET"
        assert str(request.url) == f"{GOOGLE_BASE}/interactions/v1_fixture"
        return httpx2.Response(200, json=complete_video(
            data=base64.b64encode(FAKE_MP4).decode(),
        ))

    result = GoogleVideos.resume(
        video_service(), interaction_id="v1_fixture",
        transport=httpx2.MockTransport(handler), poll_interval=0,
    )
    assert result.data == FAKE_MP4 and result.interaction_id == "v1_fixture"


@pytest.mark.parametrize(
    "payload, text",
    [
        ({"state": "FAILED", "error": {"code": VIDEO_KEY, "message": VIDEO_KEY}},
         "Video file processing failed. " + VIDEO_KEY + " · " + VIDEO_KEY),
        ({"state": "OTHER"}, "unknown state"),
        ({}, "unknown state"),
        ([], "did not contain a state"),
    ],
)
def test_video_file_state_must_be_recognized_before_download(payload, text):
    seen = []

    def handler(request):
        seen.append(str(request.url))
        return httpx2.Response(200, json=payload)

    with pytest.raises(VideoError) as error:
        GoogleVideos.resume(
            video_service(), uri=DOWNLOAD_URL, transport=httpx2.MockTransport(handler),
        )
    assert text in str(error.value)
    assert seen == [FILE_URL]


@pytest.mark.parametrize(
    "content, content_type",
    [
        (b'{"error": "broken"}', "video/mp4"),
        (b'"missing"', "application/octet-stream"),
        (b"<!doctype html><html>proxy</html>", "application/octet-stream"),
        (b"proxy failure", "text/html"),
    ],
)
def test_video_download_rejects_document_bodies(content, content_type):
    def handler(request):
        if str(request.url) == FILE_URL:
            return httpx2.Response(404)
        return httpx2.Response(200, content=content, headers={"content-type": content_type})

    with pytest.raises(VideoError, match="document instead of video"):
        GoogleVideos.resume(
            video_service(), uri=FILE_URL + ":download",
            transport=httpx2.MockTransport(handler),
        )


@pytest.mark.parametrize("phase", ["submit", "interaction", "file", "download"])
def test_video_http_errors_keep_status_and_only_safe_fields(phase):
    def handler(request):
        if request.method == "POST" and phase != "submit":
            payload = (
                {"status": "in_progress", "id": "v1_fixture"}
                if phase == "interaction" else complete_video(uri=DOWNLOAD_URL)
            )
            return httpx2.Response(200, json=payload)
        if str(request.url) == FILE_URL and phase == "download":
            return httpx2.Response(200, json={"state": "ACTIVE"})
        return httpx2.Response(
            403, json={"error": {"code": VIDEO_KEY, "message": f"denied\n{VIDEO_KEY}"}},
            headers={"X-Private-Hint": "header-secret"},
        )

    with pytest.raises(VideoError) as error:
        GoogleVideos.generate(
            video_service(), "Orbit", transport=httpx2.MockTransport(handler),
            poll_interval=0,
        )
    assert error.value.status_code == 403
    assert str(error.value) == f"HTTP 403 (Forbidden). {VIDEO_KEY} · denied {VIDEO_KEY}"


def test_video_wait_and_http_are_both_bounded_without_a_stop_event():
    requests = []

    def metadata(request):
        requests.append(str(request.url))
        return httpx2.Response(200, json={"state": "PROCESSING"})

    with pytest.raises(VideoError, match="no response within"):
        GoogleVideos.resume(
            video_service(), uri=DOWNLOAD_URL, seconds=0.15, poll_interval=4,
            transport=httpx2.MockTransport(metadata),
        )
    assert requests == [FILE_URL]

    entered = threading.Event()
    release = threading.Event()
    finished = threading.Event()

    def blocked(request):
        entered.set()
        try:
            release.wait(timeout=1)
            return httpx2.Response(200, content=FAKE_MP4)
        finally:
            finished.set()

    started = time.monotonic()
    try:
        with pytest.raises(VideoError, match="no response within"):
            GoogleVideos.resume(
                video_service(), uri=FILE_URL, seconds=0.15,
                transport=httpx2.MockTransport(blocked),
            )
        assert entered.is_set() and not finished.is_set()
        assert time.monotonic() - started < 0.9
    finally:
        release.set()
        assert finished.wait(timeout=1)


def test_expired_video_get_closes_the_active_stream_without_a_stop_event():
    started = threading.Event()
    closed = threading.Event()
    exited = threading.Event()
    chunks = []
    worker = []

    class VideoStream(httpx2.SyncByteStream):
        def __iter__(self):
            worker.append(threading.current_thread())
            try:
                started.set()
                chunks.append(FAKE_MP4)
                yield FAKE_MP4
                assert closed.wait(timeout=1)
                chunks.append(b"late chunk")
                yield b"late chunk"
            finally:
                exited.set()

        def close(self):
            closed.set()

    response = httpx2.Response(200, stream=VideoStream())
    with pytest.raises(VideoError, match="no response within"):
        GoogleVideos.resume(
            video_service(), uri=FILE_URL, seconds=0.15,
            transport=httpx2.MockTransport(lambda request: response),
        )
    assert started.is_set() and closed.is_set()
    assert response.is_closed
    assert exited.wait(timeout=0.3)
    worker[0].join(timeout=0.3)
    assert not worker[0].is_alive()
    assert len(chunks) <= 2


@pytest.mark.parametrize("cancel_by_stop", [False, True], ids=["deadline", "stop"])
def test_cancelled_get_closes_late_response_without_consuming_body(cancel_by_stop):
    release_headers = threading.Event()
    closed = threading.Event()
    stop = threading.Event() if cancel_by_stop else None
    workers = []
    chunks = []

    class VideoStream(httpx2.SyncByteStream):
        def __iter__(self):
            chunks.append(FAKE_MP4)
            yield FAKE_MP4

        def close(self):
            closed.set()

    response = httpx2.Response(200, stream=VideoStream())

    def send(request):
        workers.append(threading.current_thread())
        if stop is not None:
            stop.set()
        assert release_headers.wait(timeout=2)
        return response

    try:
        with pytest.raises(Stopped if cancel_by_stop else VideoError):
            GoogleVideos.resume(
                video_service(), uri=FILE_URL, stop=stop,
                seconds=1 if cancel_by_stop else 0.2,
                transport=httpx2.MockTransport(send),
            )
        assert workers and not closed.is_set()
        if stop is not None:
            stop.clear()
    finally:
        release_headers.set()
    assert closed.wait(timeout=0.5)
    workers[0].join(timeout=0.5)
    assert not workers[0].is_alive()
    assert response.is_closed and not chunks


@pytest.mark.parametrize("encoding, bom", [
    ("utf-16-le", b"\xff\xfe"), ("utf-16-be", b"\xfe\xff"),
])
@pytest.mark.parametrize("document", ['  {"error":"unavailable"}', " <!doctype html>",
                                      ' "unavailable"'])
def test_video_generate_and_resume_reject_utf16_binary_documents(
    encoding, bom, document,
):
    uri = FILE_URL + ":download"
    submitted = []

    def handler(request):
        if request.method == "POST":
            return httpx2.Response(200, json=complete_video(uri=uri))
        if str(request.url) == FILE_URL:
            return httpx2.Response(404)
        text = " \t" * 1400 + document
        return httpx2.Response(
            200, content=bom + text.encode(encoding),
            headers={"Content-Type": "application/octet-stream"},
        )

    service = video_service()
    transport = httpx2.MockTransport(handler)
    with pytest.raises(VideoError, match="document instead of video"):
        GoogleVideos.generate(
            service, "Orbit", transport=transport,
            on_submitted=lambda **fields: submitted.append(fields),
        )
    assert submitted == [{"interaction_id": "v1_fixture", "uri": uri}]
    with pytest.raises(VideoError, match="document instead of video"):
        GoogleVideos.resume(service, uri=uri, transport=transport)


def test_generate_video_durable_pre_submit_claim_prevents_double_post(monkeypatch):
    assert crossing_of("generate_video", {"prompt": "waves"}) is not None

    svc = utility_service(
        "google",
        "Google Gemini",
        GoogleVideos.endpoint("https://generativelanguage.googleapis.com/v1beta"),
        GoogleVideos,
        model="cloud-omni",
        key="g-vid",
    )
    monkeypatch.setattr(
        media_tools, "available_media_services", lambda cap: {"google": svc},
    )

    events_order = []
    ops = {}

    def claim(op_key, **kw):
        events_order.append("claim")
        if op_key in ops:
            return dict(ops[op_key])
        ops[op_key] = {"status": "claimed", **kw}
        return None

    def update(op_key, **kw):
        events_order.append(f"update:{kw['status']}")
        ops[op_key].update({k: v for k, v in kw.items() if v is not None})

    post_count = 0

    def handler(request):
        nonlocal post_count
        if request.method == "POST":
            events_order.append("post")
            post_count += 1
            return httpx2.Response(200, json={
                "id": "int-vid-9",
                "status": "completed",
                "outputs": [{
                    "type": "video",
                    "mime_type": "video/mp4",
                    "uri": "https://generativelanguage.googleapis.com/v1beta/files/v9",
                }],
            })
        return httpx2.Response(
            200, content=FAKE_MP4, headers={"content-type": "video/mp4"},
        )

    media = transcribe.Media(
        transport=httpx2.MockTransport(handler), model_server="google",
    )
    media.video_poll_interval = 0.01

    # Simulate a crash after claim BEFORE response arrived: status stays "claimed".
    ops_crash = {}

    def crash_claim(op_key, **kw):
        if op_key in ops_crash:
            return dict(ops_crash[op_key])
        ops_crash[op_key] = {"status": "claimed", **kw}
        return None

    # Pre-seed a claimed op (unknown outcome).
    key = media_tools._video_op_key(
        None, "google", "cloud-omni", "Ocean waves", None, None, None,
    )
    ops_crash[key] = {"status": "claimed"}
    res_unknown = media_tools.generate_video(
        "Ocean waves", media=media, video_op_claim=crash_claim,
    )
    assert res_unknown.failed is True
    assert "outcome unknown, possibly charged" in res_unknown.output
    assert post_count == 0

    # Normal run verifies claim strictly precedes POST.
    res = media_tools.generate_video(
        "Sunset timelapse",
        media=media,
        video_op_claim=claim,
        video_op_update=update,
    )
    assert res.failed is False
    assert post_count == 1
    assert events_order[:2] == ["claim", "post"]
    assert res.entries[0].get("delivery") == "reference"

    # Retrying a "submitted" op with known URI resumes download with ZERO new POST.
    sub_ops = {}
    sub_key = media_tools._video_op_key(
        None, "google", "cloud-omni", "Resume clip", None, None, None,
    )
    sub_ops[sub_key] = {
        "status": "submitted",
        "interaction_id": "int-vid-9",
        "uri": "https://generativelanguage.googleapis.com/v1beta/files/v9",
    }
    res_resumed = media_tools.generate_video(
        "Resume clip",
        media=media,
        video_op_claim=lambda k, **kw: dict(sub_ops[k]),
        video_op_update=lambda k, **kw: sub_ops[k].update(kw),
    )
    assert res_resumed.failed is False
    assert post_count == 1


def test_generate_video_stop_wait_raises_stopped_with_explicit_note(monkeypatch):
    svc = utility_service(
        "google",
        "Google Gemini",
        GoogleVideos.endpoint("https://generativelanguage.googleapis.com/v1beta"),
        GoogleVideos,
        model="cloud-omni",
        key="g-vid",
    )
    monkeypatch.setattr(
        media_tools, "available_media_services", lambda cap: {"google": svc},
    )
    stop = threading.Event()

    def handler(request):
        if request.method == "POST":
            return httpx2.Response(200, json={
                "id": "int-vid-stop", "status": "in_progress",
            })
        return httpx2.Response(
            200, json={"id": "int-vid-stop", "status": "in_progress"},
        )

    media = transcribe.Media(
        transport=httpx2.MockTransport(handler), model_server="google",
    )
    media.video_poll_interval = 5.0
    notes = {}

    def stop_after_submit(op_key, **kw):
        if kw.get("status") == "submitted":
            stop.set()

    with pytest.raises(Stopped) as exc_info:
        media_tools.generate_video(
            "Slow render",
            media=media,
            stop=stop,
            notes=notes,
            video_op_claim=lambda *a, **kw: None,
            video_op_update=stop_after_submit,
        )
    assert "may still incur charges" in notes["video_stop_note"]
    assert "already submitted" in exc_info.value.output_detail
    assert "may still incur charges" in exc_info.value.output_detail

    # Already-stopped call MUST raise Stopped BEFORE calling video_op_claim.
    claimed = []
    pre_stop = threading.Event()
    pre_stop.set()
    with pytest.raises(Stopped):
        media_tools.generate_video(
            "Cancelled before claim",
            media=media,
            stop=pre_stop,
            video_op_claim=lambda *a, **kw: claimed.append(a),
        )
    assert claimed == []

    # Mid-submit stop (before on_submitted fires) reports unknown outcome.
    def mid_submit_generate(*args, **kwargs):
        raise Stopped()

    monkeypatch.setattr(GoogleVideos, "generate", mid_submit_generate)
    with pytest.raises(Stopped) as mid_exc:
        media_tools.generate_video(
            "Interrupted submit",
            media=media,
            video_op_claim=lambda *a, **kw: None,
        )
    assert "outcome is unknown" in mid_exc.value.output_detail
    assert "may incur charges" in mid_exc.value.output_detail
