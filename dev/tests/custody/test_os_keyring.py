"""Exercise the keyring subprocess boundary without using desktop credentials."""

import hashlib
import io
import subprocess
import sys
from types import SimpleNamespace

import pytest

from operating_system import keyring as os_keyring
from custody import CustodyStore


def test_keyring_uses_resolved_live_path_and_stdin(tmp_path, monkeypatch):
    live = tmp_path / "external"
    live.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(live)
    ring = os_keyring.Keyring(alias, "test", timeout_seconds=2)
    digest = hashlib.sha256(str(live).encode()).hexdigest()
    assert ring.account == digest
    answers = iter(["", "", "value"])

    def run(command, **options):
        assert command[:6] == [sys.executable, "-B", "-X", "utf8", "-m", "operating_system.keyring"]
        assert command[-2:] == ["test", digest]
        assert options["timeout"] == 2
        assert options["input"] == ("value" if command[6] == "set" else "")
        assert options["capture_output"] and options["text"]
        return subprocess.CompletedProcess(command, 0, next(answers))

    monkeypatch.setattr(subprocess, "run", run)
    assert ring.get() is None
    ring.set("value")
    assert ring.get() == "value"


def test_staged_custody_uses_the_same_key_as_external_live_store(tmp_path, monkeypatch):
    monkeypatch.delenv("ZERO_CUSTODY_BACKEND", raising=False)
    live = "/var/lib/example/external"
    monkeypatch.setenv("ZERO_CUSTODY_DIR", live)
    staged = CustodyStore(tmp_path / "staging", live_custody_dir=live)
    assert staged._desktop_keyring().account == CustodyStore()._desktop_keyring().account
    assert staged._desktop_keyring().account == hashlib.sha256(live.encode()).hexdigest()


@pytest.mark.parametrize("operation", ["get", "set"])
@pytest.mark.parametrize("timeout", [False, True])
def test_keyring_failure_and_timeout(tmp_path, monkeypatch, operation, timeout):
    def run(command, **options):
        if timeout:
            raise subprocess.TimeoutExpired(command, options["timeout"])
        return subprocess.CompletedProcess(command, 1)

    monkeypatch.setattr(subprocess, "run", run)
    ring = os_keyring.Keyring(tmp_path, "test")
    with pytest.raises(subprocess.TimeoutExpired if timeout else OSError):
        ring.exchange(operation)


@pytest.mark.parametrize("chained", [True, False])
@pytest.mark.parametrize("allowed", [True, False])
def test_backend_selection(monkeypatch, chained, allowed):
    values = {}

    class Desktop:
        __module__ = "keyring.backends.kwallet"

        def get_password(self, service, account):
            return values.get((service, account))

        def set_password(self, service, account, value):
            values[service, account] = value

    class Plaintext(Desktop):
        __module__ = "keyrings.alt.file"

    class Chain:
        __module__ = "keyring.backends.chainer"
        backends = [Plaintext(), Desktop()] if allowed else [Plaintext()]

    backend = Chain() if chained else Chain.backends[-1]
    monkeypatch.setitem(sys.modules, "keyring", SimpleNamespace(get_keyring=lambda: backend))
    monkeypatch.setattr(sys, "stdin", io.StringIO("token"))
    output = io.StringIO()
    monkeypatch.setattr(sys, "stdout", output)
    for command in ("set", "get", "unsupported"):
        monkeypatch.setattr(sys, "argv", ["os_keyring", command, "test", "user"])
        assert os_keyring.main() == (0 if allowed and command != "unsupported" else 1)
    assert values == ({("test", "user"): "token"} if allowed else {})
    assert output.getvalue() == ("token" if allowed else "")
