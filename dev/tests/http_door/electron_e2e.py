"""Explicit desktop suite. The first run installs Electron from the locked manifest."""

import os

from apps.http_door import desktop
from operating_system.linux.desktop import VirtualDesktop
from workbench_case import exercise


def test_electron_workbench(paths, tmp_path, monkeypatch):
    # Scope runtime installation to a disposable cache. Keep Electron's own
    # profile, display, clipboard, keyboard, and DBus on the nested desktop.
    with monkeypatch.context() as installation:
        cache = os.environ.get("ZERO_DESKTOP_TEST_CACHE", str(tmp_path / "cache"))
        installation.setenv("XDG_CACHE_HOME", cache)
        installed = desktop.runtime()
    display = VirtualDesktop(1580, 1080)
    try:
        display.start()
        assert display.env["DISPLAY"] != os.environ.get("DISPLAY")
        for name, value in display.env.items():
            monkeypatch.setenv(name, value)
        if "DBUS_SESSION_BUS_ADDRESS" not in display.env:
            monkeypatch.delenv("DBUS_SESSION_BUS_ADDRESS", raising=False)
        monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
        monkeypatch.setenv("XDG_SESSION_TYPE", "x11")
        monkeypatch.setenv("SHELL", "/bin/bash")
        monkeypatch.setenv("XDG_CACHE_HOME", cache)
        monkeypatch.setenv("ZERO_DEV_HOME", str(paths.home))
        exercise(paths, tmp_path, installed=installed, display=display)
    finally:
        display.close()
