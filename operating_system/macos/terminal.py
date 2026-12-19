"""Desktop services available to terminal clients."""

CAPTURE_BINARIES = ("sox",)
PLAYBACK_BINARIES = ("afplay", "ffplay")


def clipboard_commands(env):
    yield ["pbcopy"], ["pbpaste"]


def light_theme(run):
    from Foundation import NSUserDefaults
    return NSUserDefaults.standardUserDefaults().stringForKey_("AppleInterfaceStyle") != "Dark"
