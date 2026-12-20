"""Offline tests for IMAGE_APIS (OpenAI + Google) and `generate_image` tool."""

import base64
import json
from pathlib import Path

import httpx2
import pytest
from credential_fixtures import utility_service

from components.media import tools as media_tools, transcribe
from components.model.apis import IMAGE_APIS
from components.model.apis.images import GoogleImages, ImageError, OpenAIImages
from components.permissions.approval import crossing_of

TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk"
    "+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


def test_image_registry_includes_openai_and_google():
    assert set(IMAGE_APIS) == {"openai_images", "google_images"}


@pytest.mark.parametrize(
    "api, images",
    [(OpenAIImages, ()), (OpenAIImages, (("source.png", TINY_PNG, "image/png"),)),
     (GoogleImages, ())],
)
def test_image_apis_keep_named_http_error_fields(api, images):
    key = "image/key fixture"
    service = utility_service(
        "image", "Images", "https://image.example/v1", api, "image-model", key,
    )
    transport = httpx2.MockTransport(lambda request: httpx2.Response(
        422, json={"error": {"code": key, "message": "bad image%2Fkey+fixture"}},
        headers={"X-Private": "header-secret"},
    ))
    with pytest.raises(ImageError) as error:
        api.generate(service, "Draw an icon", transport=transport, source_images=images)
    assert str(error.value) == (
        f"HTTP 422 (Unprocessable Content). {key} · bad image%2Fkey+fixture"
    )


@pytest.mark.parametrize("standalone", [False, True])
def test_svg_source_is_rejected_by_image_edit_and_video_tools_before_reading(
    standalone, tmp_path, monkeypatch,
):
    from types import SimpleNamespace

    from components.attachments.store import short_id_of

    attachment_id = "attachment-fixture"
    svg = tmp_path / f"{short_id_of(attachment_id)}-drawing.svg"
    svg.write_text('<svg xmlns="http://www.w3.org/2000/svg"></svg>')
    attachments = SimpleNamespace(resolve=lambda aid: {
        "path": svg, "name": "drawing.svg", "media_type": "image/svg+xml",
    })
    source = (
        {"attachments_dir": tmp_path} if standalone
        else {"session_attachments": attachments}
    )

    def reject_read(*args, **kwargs):
        pytest.fail("the raster tools may not read this SVG")

    monkeypatch.setattr(Path, "read_bytes", reject_read)
    monkeypatch.setattr(Path, "open", reject_read)
    media = transcribe.Media(
        model_server="google",
        transport=httpx2.MockTransport(
            lambda request: pytest.fail("the raster tools may not send this SVG"),
        ),
    )
    image = media_tools.generate_image(
        "Edit this", source_attachment_ids=[attachment_id], media=media, **source,
    )
    video = media_tools.generate_video(
        "Animate this", reference_attachment_ids=[attachment_id], media=media, **source,
    )
    for result in (image, video):
        assert result.failed and "unsupported image type image/svg+xml" in result.text


def test_openai_images_generation_and_edits():
    seen = []

    def handler(request):
        seen.append((str(request.url), request.headers.get("content-type", "")))
        return httpx2.Response(200, json={
            "output_format": "png",
            "data": [{
                "b64_json": base64.b64encode(TINY_PNG).decode("ascii"),
                "revised_prompt": "A crisp monochrome icon",
            }],
        })

    svc = utility_service(
        "openai",
        "OpenAI",
        OpenAIImages.endpoint("https://api.openai.com/v1"),
        OpenAIImages,
        model="studio-image",
        key="sk-img",
    )
    gen = OpenAIImages.generate(
        svc, "Draw an icon", size="1024x1024", transport=httpx2.MockTransport(handler),
    )
    assert len(gen.images) == 1
    assert gen.images[0].data == TINY_PNG
    assert gen.revised_prompt == "A crisp monochrome icon"
    assert seen[0][0] == "https://api.openai.com/v1/images/generations"

    edited = OpenAIImages.generate(
        svc,
        "Make it brighter",
        source_images=[("orig.png", TINY_PNG, "image/png")],
        transport=httpx2.MockTransport(handler),
    )
    assert len(edited.images) == 1
    assert seen[1][0] == "https://api.openai.com/v1/images/edits"
    assert "multipart/form-data" in seen[1][1]


def test_google_images_generate_content_response_modalities():
    seen = {}

    def handler(request):
        seen["url"] = str(request.url)
        seen["body"] = json.loads(request.content)
        return httpx2.Response(200, json={
            "candidates": [{
                "content": {
                    "parts": [{
                        "inlineData": {
                            "mimeType": "image/png",
                            "data": base64.b64encode(TINY_PNG).decode("ascii"),
                        },
                    }],
                },
            }],
        })

    svc = utility_service(
        "google",
        "Google Gemini",
        GoogleImages.endpoint("https://generativelanguage.googleapis.com/v1beta"),
        GoogleImages,
        model="cloud-image",
        key="g-img",
    )
    res = GoogleImages.generate(
        svc, "Minimal diagram", aspect_ratio="16:9",
        transport=httpx2.MockTransport(handler),
    )
    assert seen["url"].endswith("/models/cloud-image:generateContent")
    assert seen["body"]["generationConfig"]["responseModalities"] == ["IMAGE"]
    assert seen["body"]["generationConfig"]["imageConfig"]["aspectRatio"] == "16:9"
    assert res.images[0].data == TINY_PNG


def test_generate_image_tool_permission_gating_and_deliverable(monkeypatch):
    assert crossing_of("generate_image", {"prompt": "cat"}) is not None

    svc = utility_service(
        "openai",
        "OpenAI",
        OpenAIImages.endpoint("https://api.openai.com/v1"),
        OpenAIImages,
        model="studio-image",
        key="sk-img",
    )
    monkeypatch.setattr(
        media_tools, "available_media_services", lambda cap: {"openai": svc},
    )

    transport = httpx2.MockTransport(lambda req: httpx2.Response(200, json={
        "output_format": "png",
        "data": [{"b64_json": base64.b64encode(TINY_PNG).decode("ascii")}],
    }))
    # Cross-provider refused under auto.
    media = transcribe.Media(transport=transport, model_server="deepseek")
    refused = media_tools.generate_image("A star", media=media)
    assert refused.failed is True

    # Same provider succeeds with inline reference deliverable card.
    media.model_server = "openai"
    ok = media_tools.generate_image("A star", media=media)
    assert ok.failed is False
    assert ok.fields["count"] == 1
    assert len(ok.entries) == 1
    entry = ok.entries[0]
    assert entry.type == "attachments/file"
    assert entry.get("delivery") == "reference"
    assert entry.get("media_type") == "image/png"
    assert entry.get("width") == 1 and entry.get("height") == 1
