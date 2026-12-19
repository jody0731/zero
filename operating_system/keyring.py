"""The OS keyring, isolated so a locked desktop cannot hold a server thread."""

import hashlib
import subprocess
import sys
from pathlib import Path


def keyring_launcher(code):
    from operating_system import SYSTEM

    generation = code.parent
    if SYSTEM == "macos" and generation.parent.name == "versions" and code.name == "zero":
        # All installed processes use the same executable for Keychain ACLs,
        # including direct Python entries and an external PATH dispatcher.
        return str(generation.parents[1] / "launcher" / "zero")
    return getattr(sys, "_zero_launcher", None)


class Keyring:
    def __init__(self, live_custody_dir, service, *, timeout_seconds=5):
        self.account = hashlib.sha256(str(Path(live_custody_dir).resolve()).encode()).hexdigest()
        self.service = service
        self.timeout_seconds = timeout_seconds

    def exchange(self, operation, value=""):
        launcher = keyring_launcher(Path(__file__).resolve().parents[1])
        command = ([launcher, "--keyring-entry"] if launcher else
                   [sys.executable, "-B", "-X", "utf8", "-m", "operating_system.keyring"])
        result = subprocess.run(
            [*command, operation, self.service, self.account],
            input=value, capture_output=True, text=True, timeout=self.timeout_seconds,
            cwd=Path(__file__).resolve().parents[1],
        )
        if result.returncode:
            raise OSError("OS keyring unavailable")
        return result.stdout

    def get(self):
        return self.exchange("get") or None

    def set(self, value):
        self.exchange("set", value)


def desktop_backend():
    from operating_system import SYSTEM
    if SYSTEM == "windows":
        from operating_system.windows import keyring as backend
        return backend

    import keyring

    supported = ({"keyring.backends.macOS"} if SYSTEM == "macos"
                 else {"keyring.backends.SecretService", "keyring.backends.kwallet"})
    backend = keyring.get_keyring()
    if type(backend).__module__ == "keyring.backends.chainer":
        backend = next((item for item in backend.backends
                        if type(item).__module__ in supported), None)
    if type(backend).__module__ not in supported:
        raise OSError("OS keyring unavailable")
    return backend


def main():
    try:
        backend = desktop_backend()
        operation, service, account = sys.argv[1:]
        if operation == "get":
            sys.stdout.write(backend.get_password(service, account) or "")
        elif operation == "set":
            backend.set_password(service, account, sys.stdin.read())
        else:
            return 1
        return 0
    except Exception:
        return 1


if __name__ == "__main__":
    if not __package__:
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    sys.exit(main())
