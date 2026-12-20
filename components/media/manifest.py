"""Component manifest for media (speech, dictation, and media generation)."""

import shutil

from components.media import SETTINGS, entries, tools as media_tools, transcribe
from components.media.service import MediaService
from components.model import SERVICE_AUTO
from core import tools
from core.components import ComponentManifest, Diagnostic, ServiceBuild, SessionBuild

from operating_system import audio


def register():
    tools.add(*transcribe.TOOLS, *media_tools.TOOLS)


def prepare_session(build: SessionBuild):
    media = build.options.get("media")
    build.tool_context["media"] = (
        media if media is not None else transcribe.Media()
    )
    build.tool_context["media_ask"] = build.ask
    for key in ("stt_service", "tts_service", "image_service", "video_service"):
        if key in build.options:
            chosen = build.options[key]
        elif key in build.settings:
            chosen = build.settings[key]
        else:
            chosen = build.limits[key]
        if chosen is None:
            chosen = SERVICE_AUTO
        build.settings[key] = chosen
    if "auto_speak" in build.options:
        auto_speak = build.options["auto_speak"]
    elif "auto_speak" in build.settings:
        auto_speak = build.settings["auto_speak"]
    else:
        auto_speak = build.limits["auto_speak"]
    build.settings["auto_speak"] = auto_speak or "off"


def after_session(session, build: SessionBuild):
    session.tool_context["media_session"] = session
    media = session.tool_context.get("media")
    if media is not None:
        media.bind_session(session)


def service(build: ServiceBuild):
    return MediaService(
        transport=build.options.get("media_transport"),
        ws_connect=build.options.get("media_ws_connect"),
    )


def audio_binary_notes(which=shutil.which):
    """Report optional OS audio capture and playback binaries for TUI/CLI."""
    cap_name, cap_path = audio.capture_binary(which)
    play_name, play_path = audio.playback_binary(which)
    return [
        Diagnostic.optional(
            "host", cap_path,
            f"Optional {cap_name} (terminal audio capture): {cap_path}" if cap_path else
            f"Optional {' / '.join(audio.CAPTURE_BINARIES)} not found "
            "(terminal mic capture unavailable. File transcription and browser mic still work.)",
            "optional_binary",
        ),
        Diagnostic.optional(
            "host", play_path,
            f"Optional {play_name} (terminal audio playback): {play_path}" if play_path else
            f"Optional {' / '.join(audio.PLAYBACK_BINARIES)} not found "
            "(terminal audio playback unavailable. Browser Listen and --output still work.)",
            "optional_binary",
        ),
    ]


def doctor(workspace=None):
    """Report optional local STT and OS audio binaries."""
    kind, found = transcribe.local_stt_binary(shutil.which)
    return [
        Diagnostic.optional(
            "host", found,
            f"Optional {kind} (local offline speech-to-text): {found}" if found else
            "Optional whisper-cli / whisper not found (local offline speech-to-text unavailable. "
            "Configured server STT still works.)",
            "optional_binary",
        ),
        *audio_binary_notes(shutil.which),
    ]


MANIFEST = ComponentManifest(
    name="media",
    order=78,
    settings=SETTINGS,
    entries=entries.ENTRY_SPECS,
    prepare_session=prepare_session,
    after_session=after_session,
    service=service,
    doctor=doctor,
)
