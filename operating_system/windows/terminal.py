"""Desktop services available to terminal clients."""

import winreg


CAPTURE_BINARIES = ("sox",)
PLAYBACK_BINARIES = ("ffplay", "winsound")


def clipboard_commands(env):
    # Clipboard contents are data on stdin and stdout, separate from the script.
    base = ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command"]
    write = ("[Console]::InputEncoding = [Text.UTF8Encoding]::new($false); "
             "Set-Clipboard -Value ([Console]::In.ReadToEnd()) -ErrorAction Stop")
    read = ("[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false); "
            "[Console]::Write((Get-Clipboard -Raw -ErrorAction Stop))")
    yield [*base, write], [*base, read]


def light_theme(run):
    key = r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize"
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as preferences:
        return bool(winreg.QueryValueEx(preferences, "AppsUseLightTheme")[0])
