"""Desktop services available to terminal clients."""

import shutil


GDBUS = shutil.which("gdbus")
CAPTURE_BINARIES = ("pw-record", "arecord")
PLAYBACK_BINARIES = ("pw-play", "paplay", "ffplay", "aplay")


def clipboard_commands(env):
    if env.get("WAYLAND_DISPLAY"):
        yield ["wl-copy"], ["wl-paste", "--no-newline"]
    if env.get("DISPLAY"):
        yield ["xclip", "-selection", "clipboard"], ["xclip", "-selection", "clipboard", "-o"]
        yield ["xsel", "--clipboard", "--input"], ["xsel", "--clipboard", "--output"]


def light_theme(run):
    if not GDBUS:
        return False
    done = run(
        [GDBUS, "call", "--session", "--dest", "org.freedesktop.portal.Desktop",
         "--object-path", "/org/freedesktop/portal/desktop",
         "--method", "org.freedesktop.portal.Settings.Read",
         "org.freedesktop.appearance", "color-scheme"],
        capture_output=True, text=True, timeout=1,
    )
    return done.returncode == 0 and "uint32 2" in done.stdout
