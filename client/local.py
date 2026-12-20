"""Select a local server without loading the harness or starting it during discovery."""

import hashlib
import os
from pathlib import Path

from operating_system import door
from client import launcher
from client.transport import default_home
from client.connection import Connection, ProtocolError


def _display_name(value):
    return "".join(ch for ch in value if " " <= ch <= "~").strip()[:64]


def _lexical_path(raw):
    """Expand `~` and relativize lexically without resolving symlinks (matches `paths.py`)."""
    return Path(os.path.abspath(os.path.expanduser(str(raw))))


def _default_home():
    return Path(default_home())


class ClientPaths:
    """Minimal ZERO home layout for `ZeroClient` without importing `paths.py`."""

    def __init__(self, home=None):
        if home is None:
            base = _default_home()
        else:
            base = _lexical_path(home)
        self.home = base
        self.state = base / "state"
        self.server_log = self.home / "logs" / "server.log"
        self.app_token = base / "app-token"
        self.run = door.run_folder(base)
        self.socket = self.run / "zero.sock"
        self.lock = self.run / "server.lock"
        self.start_lock = self.run / "start.lock"
        usual = _lexical_path(Path.home() / ".zero")
        if base == usual:
            self.unit = "zero-server"
        else:
            tag = hashlib.sha256(str(base).encode()).hexdigest()[:8]
            self.unit = f"zero-server-{tag}"

    def environment(self):
        """Mirror `paths.Paths.environment()` so custody and identity env vars survive launch."""
        env = {"ZERO_HOME": str(self.home)}
        if mirror := os.environ.get("ZERO_RELEASES_URL"):
            env["ZERO_RELEASES_URL"] = mirror
        if self.home == _default_home() and os.environ.get("ZERO_CUSTODY_DIR"):
            custody = _lexical_path(os.environ["ZERO_CUSTODY_DIR"])
            env["ZERO_CUSTODY_DIR"] = str(custody)
        if app_name := _display_name(os.environ.get("ZERO_APP_NAME", "")):
            env["ZERO_APP_NAME"] = app_name
        if device_name := _display_name(os.environ.get("ZERO_DEVICE_NAME", "")):
            env["ZERO_DEVICE_NAME"] = device_name
        return env


class LocalClient:
    """A lazily started local connection shared by timeline and orchestration clients."""

    def __init__(
        self,
        *,
        paths=None,
        home=None,
        connection=None,
        ensure=None,
        source="zero_client",
        actor=None,
        auto_start=True,
    ):
        if connection is not None:
            self.connection = connection
            self.paths = connection.paths
        else:
            self.paths = paths if paths is not None else ClientPaths(home)
            if ensure is None and auto_start:
                ensure = lambda: launcher.ensure_server(self.paths)
            self.connection = Connection(
                self.paths,
                ensure=ensure,
                source=source,
                actor=actor,
            )

    def _certify_selection(self, model, effort):
        """Verify cached/live tool+effort certification for an explicit model choice.

        Returns the verified OAuth `registration_id` when the model server uses
        account sign-in (failing closed if missing), or `None` for non-OAuth servers.
        """
        feat = self.connection.features(model, cached_only=True, tools=True)
        tools_error = feat.get("tools_error")
        uses_oauth = bool(feat.get("uses_oauth"))
        reg_id = feat.get("registration_id")
        te = feat.get("thinking_effort") or {}
        values = te.get("values") or ()
        evidence = te.get("evidence") or {}
        if uses_oauth and not reg_id:
            raise ProtocolError(
                f"{model} requires an active OAuth account registration."
            )
        if uses_oauth or reg_id is not None:
            if effort not in (None, "default"):
                verified = (
                    not tools_error
                    and effort in values
                    and evidence.get(effort) is True
                )
                if not verified:
                    probed = self.connection.features(
                        model, test=True, tools=True, effort=effort,
                    )
                    tools_error = probed.get("tools_error")
                    reg_id = probed.get("registration_id")
                    te = probed.get("thinking_effort") or {}
                    values = te.get("values") or ()
                    evidence = te.get("evidence") or {}
                    if tools_error:
                        raise ProtocolError(
                            f"{model} tools check failed: {tools_error}"
                        )
                    if not reg_id or effort not in values or evidence.get(effort) is not True:
                        raise ProtocolError(
                            f"{model} has no verified {effort} effort with tools on this account."
                        )
            else:
                if tools_error:
                    raise ProtocolError(f"{model} tools check failed: {tools_error}")
                if not te.get("default_supported", True):
                    raise ProtocolError(
                        f"{model} does not support default effort with tools on this account."
                    )
            return reg_id
        if tools_error:
            raise ProtocolError(f"{model} tools check failed: {tools_error}")
        return None
