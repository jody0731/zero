"""Provider directory responses with invented models for isolated adapter tests."""

import httpx2

from components.model import directory, servers
from components.model.providers import openai


def chat_metadata(model, seen=None):
    """A large input cap and a separate output cap exercise session compaction."""
    if model in ("prism", "prism-pro", "prism-flex"):
        return dict(context_window=1_050_000, max_input_tokens=922_000, max_output_tokens=128_000,
                    input_modalities=["text", "image", "pdf"], output_modalities=["text"],
                    tool_calling=True, supports_search_tool=True,
                    supported_reasoning_levels=["low", "medium", "high", "xhigh", "max"])
    if model in ("prism-small", "prism-standard"):
        return dict(context_window=400_000, max_input_tokens=272_000, max_output_tokens=128_000,
                    input_modalities=["text", "image", "pdf"], output_modalities=["text"],
                    tool_calling=True, supports_search_tool=True,
                    supported_reasoning_levels=["none", "low", "medium", "high", "xhigh"])
    return {}


def codex_page():
    rows = []
    for index, name in enumerate(("prism", "prism-flex", "prism-small", "prism-pro", "prism-standard")):
        item = chat_metadata(name)
        efforts = item.pop("supported_reasoning_levels")
        if name == "prism-flex":
            efforts = ["persistent", *efforts, "ultra"]
        rows.append({"slug": name, "priority": index, **item, "visibility": "list",
                     "supported_reasoning_levels": [{"effort": level} for level in efforts]})
    return {"models": rows}


def endpoint(request):
    """Return an HTTP response only for public listing paths. No network fallback."""
    url = str(request.url)
    if request.method != "GET":
        return
    if url == openai.CODEX_DIRECTORY:
        return httpx2.Response(200, json=codex_page())
    if url == "https://api.openai.com/v1/models":
        records = [{"id": row["slug"]} for row in codex_page()["models"]]
        records.extend({"id": name} for name in (
            "studio-transcribe", "studio-live-transcribe", "studio-realtime-small", "studio-image",
        ))
        records.extend({"id": name, "context_window": 128_000, "reasoning": False,
                        "input_modalities": ["text"]} for name in ("classic", "classic-fast", "plain-chat", "classic-0613"))
        records.append({"id": "speech-preview", "context_window": 128_000,
                        "input_modalities": ["text", "audio"], "supported_endpoints": ["/chat/completions"]})
        return httpx2.Response(200, json={"data": records})
    if url == "https://openrouter.ai/api/v1/models":
        return httpx2.Response(200, json={"data": [
            {"id": "openai/prism-small", "context_length": 32_768, "supported_parameters": ["tools"]},
        ]})
    if url == "https://api.deepseek.com/v1/models":
        return httpx2.Response(200, json={"data": [
            {"id": "swift", "context_window": 1_048_576, "max_output_tokens": 393_216,
             "effort": {"supported_levels": ["low", "high", "max"], "default_level": "high"},
             "input_modalities": ["text", "image"], "output_modalities": ["text"], "tool_calling": True},
            {"id": "swift-pro", "context_window": 130_000, "input_modalities": ["text"]},
        ]})
    if url == "https://generativelanguage.googleapis.com/v1beta/models":
        rows = [{"name": "models/" + name, "inputTokenLimit": 1_048_576, "outputTokenLimit": 65_536,
                 "thinking": True, "inputModalities": ["text", "image", "audio", "video", "pdf"],
                 "toolCalling": True, "supportedGenerationMethods": ["generateContent", "batchGenerateContent"]}
                for name in ("aurora", "aurora-slow", "cloud-preview", "cloud-small")]
        rows.extend({"name": "models/" + name, "supportedGenerationMethods": ["generateContent"]}
                    for name in ("cloud-transcribe", "cloud-tts", "cloud-image", "cloud-omni"))
        rows.append({"name": "models/cloud-transcribe-live", "supportedGenerationMethods": ["bidiGenerateContent"]})
        return httpx2.Response(200, json={"models": rows})


def discover(*names):
    for name in names:
        server = servers.find(name)
        key = servers.api_key(server)
        directory.listing(server.url, key, server=name)
        if not servers.environment_key(server):
            saved = servers.saved_entry(name, server.url, servers.read_keys())
            directory.bind_saved(name, server.url, saved["slot_id"], key)
