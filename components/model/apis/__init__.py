"""The APIs ZERO speaks to model servers, a file each. A server can pin
its API in models.toml. Otherwise ZERO prefers Responses and uses Chat
Completions where the endpoint or model requires it.

Each API adapter defines `NAME`, `TITLE`, `FEATURES` (what ZERO may ask of a
model through the API's standard fields; what a model honours of them is
measured, features.py), `MIN_OUTPUT_TOKENS` (the fewest output tokens a
request may ask for), `request_options(server, *, encrypted=False,
zero_temperature=False)`, `keeps_continuation(server)`, `open_stream(client,
model, conversation, **request)` (one streamed request from ZERO's entries
and the request's standard fields: tools, effort, json_schema, json_mode,
temperature, max_output_tokens), `fold(draft, event)` (one event into the
reply's draft, core/llm.py), and optional `alive(event)`. ZERO sends each
API's standard fields as they are and reads replies by its contract, whatever
the server: what a server doesn't honour is the server's, measured and said,
never patched.
"""

from dataclasses import dataclass
from urllib.parse import urlsplit


from components.model import (
    ModalitySupport,
    ModelCapabilities,
    SERVICE_AUTO,
    SERVICE_OFF,
)
from components.model.apis import (
    chat_completions,
    deepseek_search,
    google_interactions,
    images,
    moonshot_search,
    responses,
    stt,
    stt_live,
    tavily_search,
    tts,
    videos,
)
from components.model.apis.search import is_http_url
from components.model.apis.transport import private

APIS = {
    api.NAME: api
    for api in (chat_completions, responses, google_interactions)
}
DEFAULT = "responses"

# Adapter-declared capabilities per wire API, intersected with resolved model
# capabilities to compute effective support per (model, endpoint, api, role).
ADAPTER_CAPABILITIES = {
    "responses": ModelCapabilities(
        input=ModalitySupport(
            text=True, image=True, audio=False, video=False, pdf=True,
        ),
        output=ModalitySupport(
            text=True, image=False, audio=False, video=False, pdf=False,
        ),
        reasoning=True,
        tool_calling=True,
        api="responses",
    ),
    "chat_completions": ModelCapabilities(
        input=ModalitySupport(
            text=True, image=True, audio=True, video=False, pdf=True,
        ),
        output=ModalitySupport(
            text=True, image=False, audio=False, video=False, pdf=False,
        ),
        reasoning=True,
        tool_calling=True,
        api="chat_completions",
    ),
    "google_interactions": ModelCapabilities(
        input=ModalitySupport(
            text=True, image=True, audio=True, video=True, pdf=True,
        ),
        output=ModalitySupport(
            text=True, image=False, audio=False, video=False, pdf=False,
        ),
        reasoning=True,
        tool_calling=True,
        api="google_interactions",
    ),
}


def adapter_capabilities(api_or_name, role="chat"):
    """What an API wire adapter itself supports for `role`."""
    name = (
        api_or_name if isinstance(api_or_name, str)
        else getattr(api_or_name, "NAME", None)
    )
    declared = getattr(api_or_name, "ADAPTER_CAPABILITIES", None)
    if declared is None:
        declared = ADAPTER_CAPABILITIES.get(name)
    if declared is None:
        return ModelCapabilities(
            input=ModalitySupport(text=True),
            output=ModalitySupport(text=True),
            reasoning=True,
            tool_calling=(role == "chat"),
            role=role,
            api=name,
        )
    tool_calling = declared.tool_calling if role == "chat" else False
    return ModelCapabilities(
        input=declared.input,
        output=declared.output,
        reasoning=declared.reasoning,
        tool_calling=tool_calling,
        role=role,
        api=name,
    )


# Utility capability registries (media routes register in later waves).
SEARCH_APIS = {
    api.NAME: api
    for api in (
        deepseek_search,
        responses.ResponsesSearch,
        moonshot_search,
        google_interactions.GoogleSearch,
    )
}
KEYLESS_SEARCH_APIS = (tavily_search,)
STT_APIS = {
    api.NAME: api
    for api in (stt.OpenAIAudio, stt.GoogleAudio, stt.DeepSeekAudio)
}
KEYLESS_STT_APIS = (stt.LocalWhisper,)
TTS_APIS = {
    api.NAME: api
    for api in (
        tts.OpenAISpeech,
        tts.OpenAISpeechCompat,
        tts.GoogleSpeech,
        tts.DeepSeekSpeech,
    )
}
KEYLESS_TTS_APIS = ()
IMAGE_APIS = {
    api.NAME: api
    for api in (images.OpenAIImages, images.GoogleImages)
}
KEYLESS_IMAGE_APIS = ()
VIDEO_APIS = {
    api.NAME: api
    for api in (videos.GoogleVideos,)
}
KEYLESS_VIDEO_APIS = ()

UTILITY_CAPABILITIES = {
    "search": ("search_api", "search_model", SEARCH_APIS, KEYLESS_SEARCH_APIS),
    "stt": ("stt_api", "stt_model", STT_APIS, KEYLESS_STT_APIS),
    "tts": ("tts_api", "tts_model", TTS_APIS, KEYLESS_TTS_APIS),
    "image": ("image_api", "image_model", IMAGE_APIS, KEYLESS_IMAGE_APIS),
    "video": ("video_api", "video_model", VIDEO_APIS, KEYLESS_VIDEO_APIS),
}


@dataclass(frozen=True)
class UtilityService:
    """One discovered utility service (search, stt, tts, image, video)."""

    name: str
    title: str
    url: str
    api: object
    model: str | None = None
    source: str = "keyless"
    live_model: str | None = None

    @property
    def supports_batch(self):
        return bool(self.model) or not getattr(self.api, "REQUIRES_MODEL", False)

    @property
    def has_credential(self):
        return self.source in ("custody", "environment")

    @property
    def keyless(self):
        return not self.has_credential

    @property
    def label(self):
        if self.title.casefold() == self.name:
            return self.title
        return f"{self.title} ({self.name})"


def available_keyless_apis(capability):
    return tuple(api for api in UTILITY_CAPABILITIES[capability][3]
                 if (available := getattr(api, "available", None)) is None or available())


def discover_utility_services(capability, table, source_for, *, keyless_apis=None):
    """Discover eligible utility services for `capability` with zero probes.

    `table`: configured server mapping ({name: entry}).
    `source_for` returns the connection source or None, never a secret.
    Returns `{service_name: UtilityService}` with keyed servers followed by
    keyless/local fallbacks.
    """
    api_field, model_field, registry, _ = UTILITY_CAPABILITIES[capability]
    if keyless_apis is None:
        keyless_apis = available_keyless_apis(capability)
    found = {}
    for name, entry in table.items():
        if entry.get("auth") is not None:
            continue
        api = registry.get(entry.get(api_field))
        if api is None or not (is_http_url(entry.get("url")) or private(entry.get("url"))):
            continue
        parts = urlsplit(entry["url"])
        if parts.query or parts.fragment:
            continue
        model = entry.get(model_field)
        source = source_for(name, entry)
        if source is None:
            continue
        title = entry.get("title", name)
        live_model = entry.get("stt_live_model") if capability == "stt" else None
        service = UtilityService(
            name, title, api.endpoint(entry["url"]), api, model,
            source=source, live_model=live_model,
        )
        if service.supports_batch or (capability == "stt" and stt_live.live_stt_class(service)):
            found[name] = service
    for api in keyless_apis:
        url = getattr(api, "URL", "")
        found.setdefault(
            api.NAME,
            UtilityService(api.NAME, api.TITLE, url, api),
        )
    return found


def automatic_service(services, model_server):
    """Choose once, before dispatch. A failed request never advances this order."""
    if model_server in services:
        return services[model_server]
    for source in ("custody", "private", "keyless"):
        for service in services.values():
            if service.source == source:
                return service
    return None


def eligible_utilities(services, model_server, saved):
    """The named choices in tool schemas and the admission check share a policy."""
    if saved == SERVICE_OFF:
        return {}
    if saved not in (None, SERVICE_AUTO):
        return {saved: services[saved]} if saved in services else {}
    chosen = automatic_service(services, model_server)
    return {
        name: service for name, service in services.items()
        if service is chosen or service.keyless
    }


def select_utility_service(services, model_server, saved, requested=None, *, label="Service"):
    """Resolve one service from a session pin, Auto or an eligible tool choice."""
    if saved == SERVICE_OFF:
        return None, f"{label} is off."
    if saved not in (None, SERVICE_AUTO):
        if requested is not None and requested != saved:
            return None, (
                f"{label} is set to {saved!r}. Change the session setting "
                f"to use {requested!r}."
            )
        if saved not in services:
            return None, f"{label} {saved!r} is unavailable."
        return services[saved], "selected in settings"
    if requested is not None:
        if requested not in services:
            return None, f"{label} {requested!r} is unavailable."
        if requested not in eligible_utilities(services, model_server, saved):
            return None, (
                f"{label} {requested!r} is another paid server. "
                f"Set the session setting to {requested!r} to use it."
            )
        return services[requested], "named for this lookup"
    if chosen := automatic_service(services, model_server):
        return chosen, f"Auto selected {chosen.title}"
    return None, f"No {label.lower()} is available for Auto."
