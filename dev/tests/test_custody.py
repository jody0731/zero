"""Crash boundaries, reader generations, and files the store refuses to open."""

import json
import os
from pathlib import Path
from threading import Event, Thread
from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet

import custody
import paths
from custody import CustodyError, CustodyLockedError, CustodyStore


class MemoryKeyring:
    def __init__(self):
        self.value = None
        self.gets = 0
        self.sets = 0
        self.locked = False

    def get(self):
        self.gets += 1
        if self.locked:
            raise OSError("locked")
        return self.value

    def set(self, value):
        self.sets += 1
        self.value = value


def labels(ref_id="service:sample", url="https://example.test/v1"):
    return {"ref_id": ref_id, "label": "Sample connection", "owner": "service",
            "kind": "service_secret", "target": "sample", "url": url,
            "parts": ["token"], "sites": ["example.test"],
            "username": "", "description": ""}


def values(text):
    return {"token": text}


class Crash(BaseException):
    pass


def fail_registry(monkeypatch, *, publish):
    replace = os.replace

    def fault(source, name, **options):
        if name != "auth.json":
            return replace(source, name, **options)
        if publish:
            replace(source, name, **options)
        raise Crash()

    monkeypatch.setattr(os, "replace", fault)


@pytest.mark.parametrize("action", ["add", "update", "rebind", "delete"])
@pytest.mark.parametrize("publish", [False, True], ids=["before_commit", "after_commit"])
def test_slot_and_receipt_commit_at_registry_replace(tmp_path, monkeypatch, action, publish):
    store = CustodyStore(paths.custody_dir(tmp_path))
    original = labels()
    if action == "add":
        with store.changing() as change:
            assert change.prepare() == "local_file"
    else:
        first = store.save("add", original, values("old"), ask_id="first")
    updated = labels(url="https://other.example/v1") if action == "rebind" else original
    with monkeypatch.context() as faults:
        fail_registry(faults, publish=publish)
        with pytest.raises(Crash):
            if action == "delete":
                store.delete(original["ref_id"])
            else:
                store.save("add" if action == "add" else "update", updated,
                           values("next"), ask_id="second")
    reopened = CustodyStore(store.directory)
    found = reopened.get_credential(original["ref_id"])
    assert reopened.has_receipt("second") is (publish and action != "delete")
    if publish and action == "delete" or (not publish and action == "add"):
        assert found is None
    elif publish:
        assert found[0]["url"] == updated["url"]
        assert found[1] == values("next")
        saved = reopened.save("add" if action == "add" else "update", updated,
                              values("ignored on retry"), ask_id="second")
        assert saved["slot_id"] == found[0]["slot_id"]
        assert reopened.get_credential(original["ref_id"]) == found
    else:
        assert found[0]["slot_id"] == first["slot_id"]
        assert found[0]["url"] == original["url"] and found[1] == values("old")


def test_initialization_can_stop_before_secret_creation(tmp_path, monkeypatch):
    store = CustodyStore(paths.custody_dir(tmp_path))
    original = labels()
    with monkeypatch.context() as faults:
        fail_registry(faults, publish=True)
        with pytest.raises(Crash):
            store.save("add", original, values("old"))
    assert store.storage_backend() == "local_file"
    assert not paths.auth_local_file(tmp_path).exists()
    assert store.get_secret(original["ref_id"]) is None


def test_reader_retries_when_a_writer_prunes_the_observed_slot(tmp_path, monkeypatch):
    store = CustodyStore(paths.custody_dir(tmp_path))
    before, after = labels(), labels(url="https://new.example/v2")
    store.save("add", before, values("old"))
    observed, committed = Event(), Event()
    slots = CustodyStore._slots
    results = []

    def pause_reader(self, directory, registry, secret_file, cipher):
        if not observed.is_set():
            observed.set()
            assert committed.wait(5)
        return slots(self, directory, registry, secret_file, cipher)

    monkeypatch.setattr(CustodyStore, "_slots", pause_reader)
    reader = Thread(target=lambda: results.append(store.get_credential(before["ref_id"])), daemon=True)
    reader.start()
    assert observed.wait(5)
    try:
        store.save("update", after, values("new"))
    finally:
        committed.set()
    reader.join(5)
    assert not reader.is_alive()
    (row, parts), = results
    assert row["url"] == after["url"] and parts == values("new")


@pytest.mark.parametrize("kind", ["symlink", "fifo", "owner_exec", "foreign_owner"])
@pytest.mark.parametrize("file_name", ["auth.json", "auth.local.json", "custody.lock"])
def test_refuses_unsafe_file_without_replacing_it(tmp_path, monkeypatch, kind, file_name):
    store = CustodyStore(paths.custody_dir(tmp_path))
    store.directory.mkdir(mode=0o700)
    path = store.directory / file_name
    outside = tmp_path / "outside"
    outside.write_bytes(b"unchanged")
    if kind == "symlink":
        path.symlink_to(outside)
    elif kind == "fifo":
        os.mkfifo(path, 0o600)
    else:
        path.write_bytes(b"unchanged")
        path.chmod(0o700 if kind == "owner_exec" else 0o600)
        if kind == "foreign_owner":
            inode = path.stat().st_ino
            fstat = paths.files.fstat

            def foreign(fd):
                info = fstat(fd)
                if info.st_ino != inode:
                    return info
                return SimpleNamespace(st_mode=info.st_mode, st_uid=os.getuid() + 1)

            monkeypatch.setattr(paths.files, "fstat", foreign)
    info = path.lstat()
    with pytest.raises(CustodyError):
        store.save("add", labels(), values("new"))
    assert path.lstat() == info
    assert outside.read_bytes() == b"unchanged"


@pytest.mark.parametrize("mode", [0o755, 0o600, 0o1700])
def test_refuses_insecure_directory(tmp_path, mode):
    folder = paths.custody_dir(tmp_path)
    folder.mkdir()
    folder.chmod(mode)
    with pytest.raises(CustodyError):
        CustodyStore(folder).save("add", labels(), values("value"))


def test_refuses_directory_symlink(tmp_path):
    real = tmp_path / "real"
    real.mkdir(mode=0o700)
    folder = paths.custody_dir(tmp_path)
    folder.symlink_to(real, target_is_directory=True)
    with pytest.raises(CustodyError):
        CustodyStore(folder).save("add", labels(), values("value"))
    assert not list(real.iterdir())


def test_desktop_backend_is_sticky_and_locked_keyring_fails_closed(tmp_path, monkeypatch):
    keyring = MemoryKeyring()
    folder = paths.custody_dir(tmp_path)
    store = CustodyStore(folder, keyring=keyring)
    store.save("add", labels(), values("sealed-secret"))
    assert keyring.sets == 1 and store.storage_backend() == "keyring"
    sealed = paths.auth_sealed_file(tmp_path)
    original = sealed.read_bytes()
    assert b"sealed-secret" not in original
    assert b"sealed-secret" not in paths.auth_file(tmp_path).read_bytes()
    assert store.get_secret(labels()["ref_id"]) == values("sealed-secret")
    monkeypatch.setattr("custody.store.PROBE_TTL_SECONDS", 0)
    for unavailable in ("locked", "missing", "wrong"):
        keyring.locked = unavailable == "locked"
        keyring.value = MemoryKeyring().value if unavailable != "wrong" else Fernet.generate_key()
        with pytest.raises(CustodyLockedError):
            store.get_secret(labels()["ref_id"])
        with pytest.raises(CustodyLockedError):
            store.save("update", labels(), values("different"))
        assert sealed.read_bytes() == original
        assert not paths.auth_local_file(tmp_path).exists()
    assert keyring.sets == 1


def test_locked_keyring_with_an_unrelated_key_allows_a_keyless_model(monkeypatch):
    from components.model import servers

    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    keyring = MemoryKeyring()
    store = CustodyStore(keyring=keyring)
    monkeypatch.setattr(servers, "CustodyStore", lambda: store)
    openai = servers.find("openai")
    ollama = servers.find("ollama")
    # State 1: brand-new empty Custody home permits keyless models with zero keyring calls.
    assert servers.api_key(ollama) == servers.NO_KEY
    assert keyring.gets == 0
    store.save("add", servers.credential_labels(openai.name, openai.url), {"api_key": "fixture-key"})
    assert store.storage_backend() == "keyring"
    keyring.locked = True
    monkeypatch.setattr("custody.store.PROBE_TTL_SECONDS", 0)
    gets_before = keyring.gets

    def unexpected_slots(*args):
        pytest.fail("A missing reference should not decrypt secret slots.")

    # State 2: valid locked sealed store permits keyless local models without opening secrets.
    with monkeypatch.context() as missing:
        missing.setattr(store, "_slots", unexpected_slots)
        assert servers.api_key(ollama) == servers.NO_KEY
    assert keyring.gets == gets_before
    with pytest.raises(servers.ModelCredentialError, match="Unlock the OS keyring"):
        servers.api_key(openai)

    # State 3: orphan secret file (missing auth.json) fails closed at credential lookup.
    (store.directory / custody.REGISTRY).unlink()
    with pytest.raises(CustodyError):
        store.get_credential(servers.credential_ref(ollama.name))
    with pytest.raises(servers.ModelCredentialError):
        servers.api_key(ollama)


@pytest.mark.parametrize("damage", ["orphan_file", "two_files", "backend", "missing_slot", "missing_file"])
def test_conflicting_or_incomplete_store_fails_closed(tmp_path, damage):
    store = CustodyStore(paths.custody_dir(tmp_path))
    store.save("add", labels(), values("local-secret"))
    registry, local, sealed = (paths.auth_file(tmp_path), paths.auth_local_file(tmp_path),
                                paths.auth_sealed_file(tmp_path))
    if damage == "orphan_file":
        registry.unlink()
    elif damage == "two_files":
        sealed.write_bytes(local.read_bytes())
        sealed.chmod(0o600)
    elif damage == "backend":
        local.rename(sealed)
    elif damage == "missing_slot":
        local.write_text(json.dumps({}))
    else:
        local.unlink()
    with pytest.raises(CustodyError):
        store.get_secret(labels()["ref_id"])
    with pytest.raises(CustodyError):
        store.status()
    with pytest.raises(CustodyError):
        store.delete(labels()["ref_id"])


@pytest.mark.parametrize("sealed", (False, True), ids=("local_file", "sealed"))
def test_warm_model_closes_its_client_when_only_the_secret_slot_disappears(monkeypatch, sealed):
    import httpx2
    from openai import OpenAI

    from components.model import servers
    from core import entries

    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    keyring = MemoryKeyring() if sealed else None
    store = CustodyStore(keyring=keyring)
    monkeypatch.setattr(servers, "CustodyStore", lambda: store)
    server = servers.ModelServer("openai", {**servers.catalog()["openai"], "api": "chat_completions"}, refresh=False)
    store.save("add", servers.credential_labels(server.name, server.url), {"api_key": "fixture-key"})
    requests = []

    def send(request):
        requests.append(request.headers["authorization"])
        chunk = {"choices": [{"delta": {"content": "ready"}, "finish_reason": "stop"}]}
        return httpx2.Response(200, headers={"content-type": "text/event-stream"},
                               text=f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n")

    transport = httpx2.Client(transport=httpx2.MockTransport(send))
    monkeypatch.setattr(server.api, "make_client", lambda url, key, timeout: OpenAI(
        base_url=url, api_key=key, timeout=timeout, max_retries=0, http_client=transport,
    ))
    model = servers.Model("openai/fixture", timeout=5, resolved=(server, "fixture"))
    conversation = [entries.root("text", "user", text="Are you ready?")]
    assert model.call(conversation, []).content == "ready"
    assert requests == ["Bearer fixture-key"] and not transport.is_closed

    registry = paths.auth_file().read_bytes()
    empty = json.dumps({}).encode()
    if sealed:
        paths.auth_sealed_file().write_bytes(Fernet(keyring.value).encrypt(empty))
    else:
        paths.auth_local_file().write_bytes(empty)
    assert paths.auth_file().read_bytes() == registry
    requests.clear()

    with pytest.raises(servers.ModelCredentialError, match="missing its secret slot"):
        model.call(conversation, [])
    assert transport.is_closed and model.client is None
    assert requests == []


def test_warm_model_closes_its_client_when_custody_parent_becomes_group_writable(tmp_path, monkeypatch):
    import httpx2
    from openai import OpenAI

    from components.model import servers
    from core import entries

    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    parent = tmp_path / "home"
    parent.mkdir(mode=0o700)
    store = CustodyStore(parent / "custody")
    monkeypatch.setattr(servers, "CustodyStore", lambda: store)
    server = servers.ModelServer("openai", {**servers.catalog()["openai"], "api": "chat_completions"}, refresh=False)
    store.save("add", servers.credential_labels(server.name, server.url), {"api_key": "fixture-key"})
    requests = []

    def send(request):
        requests.append(request.headers["authorization"])
        chunk = {"choices": [{"delta": {"content": "ready"}, "finish_reason": "stop"}]}
        return httpx2.Response(200, headers={"content-type": "text/event-stream"},
                               text=f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n")

    transports = []

    def make_client(url, key, timeout):
        client = httpx2.Client(transport=httpx2.MockTransport(send))
        transports.append(client)
        return OpenAI(base_url=url, api_key=key, timeout=timeout, max_retries=0, http_client=client)

    monkeypatch.setattr(server.api, "make_client", make_client)
    model = servers.Model("openai/fixture", timeout=5, resolved=(server, "fixture"))
    conversation = [entries.root("text", "user", text="Are you ready?")]
    assert model.call(conversation, []).content == "ready"
    assert requests == ["Bearer fixture-key"] and not transports[-1].is_closed

    parent.chmod(0o770)
    requests.clear()
    try:
        with pytest.raises(servers.ModelCredentialError, match="parent"):
            model.call(conversation, [])
        assert transports[-1].is_closed and model.client is None
        assert requests == []
    finally:
        parent.chmod(0o700)

    assert model.call(conversation, []).content == "ready"
    assert requests == ["Bearer fixture-key"] and not transports[-1].is_closed

    store.directory.chmod(0o755)
    requests.clear()
    try:
        with pytest.raises(servers.ModelCredentialError, match="mode 0700"):
            model.call(conversation, [])
        assert transports[-1].is_closed and model.client is None
        assert requests == []
    finally:
        store.directory.chmod(0o700)


@pytest.mark.parametrize("target", ["custody_lock", "auth_json", "auth_local_json", "locks_dir", "registration_lock"])
def test_warm_model_closes_its_client_when_custody_files_or_locks_become_unsafe(tmp_path, monkeypatch, target):
    import httpx2
    from openai import OpenAI

    from components.model import servers
    from core import entries

    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    parent = tmp_path / "home"
    parent.mkdir(mode=0o700)
    store = CustodyStore(parent / "custody")
    monkeypatch.setattr(servers, "CustodyStore", lambda: store)
    server = servers.ModelServer("openai", {**servers.catalog()["openai"], "api": "chat_completions"}, refresh=False)
    store.save("add", servers.credential_labels(server.name, server.url), {"api_key": "fixture-key"})
    registration = "a" * 64
    with store.changing_registration(registration):
        pass
    requests = []

    def send(request):
        requests.append(request.headers["authorization"])
        chunk = {"choices": [{"delta": {"content": "ready"}, "finish_reason": "stop"}]}
        return httpx2.Response(200, headers={"content-type": "text/event-stream"},
                               text=f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n")

    transports = []

    def make_client(url, key, timeout):
        client = httpx2.Client(transport=httpx2.MockTransport(send))
        transports.append(client)
        return OpenAI(base_url=url, api_key=key, timeout=timeout, max_retries=0, http_client=client)

    monkeypatch.setattr(server.api, "make_client", make_client)
    model = servers.Model("openai/fixture", timeout=5, resolved=(server, "fixture"))
    conversation = [entries.root("text", "user", text="Are you ready?")]
    assert model.call(conversation, []).content == "ready"
    assert requests == ["Bearer fixture-key"] and not transports[-1].is_closed

    targets = {
        "custody_lock": (store.directory / custody.store.LOCK_FILE, 0o644, 0o600, "mode 0600"),
        "auth_json": (store.directory / custody.store.REGISTRY, 0o644, 0o600, "mode 0600"),
        "auth_local_json": (store.directory / custody.store.SECRET_FILES["local_file"], 0o644, 0o600, "mode 0600"),
        "locks_dir": (store.directory / custody.store.LOCKS_DIR, 0o755, 0o700, "mode 0700"),
        "registration_lock": (
            store.directory / custody.store.LOCKS_DIR / f"{registration}.lock", 0o644, 0o600, "mode 0600",
        ),
    }
    path, bad_mode, safe_mode, message = targets[target]
    path.chmod(bad_mode)
    requests.clear()
    try:
        with pytest.raises(servers.ModelCredentialError, match=message):
            model.call(conversation, [])
        assert transports[-1].is_closed and model.client is None
        assert requests == []
    finally:
        path.chmod(safe_mode)

    assert model.call(conversation, []).content == "ready"
    assert requests == ["Bearer fixture-key"] and not transports[-1].is_closed


def test_stale_temporary_files_are_pruned_under_lock(tmp_path):
    store = CustodyStore(paths.custody_dir(tmp_path))
    store.directory.mkdir(mode=0o700)
    temporary = store.directory / ".tmp-abandoned"
    temporary.write_text("uncommitted data")
    temporary.chmod(0o600)
    store.save("add", labels(), values("live"))
    assert not temporary.exists()
    assert store.get_secret(labels()["ref_id"]) == values("live")


def test_storage_backend_probe_is_single_flight_and_cached(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    monkeypatch.delenv("ZERO_CUSTODY_BACKEND", raising=False)
    store = CustodyStore(paths.custody_dir(tmp_path))
    probes = []

    class SlowKeyring:
        def get(self):
            probes.append(1)
            return None

    monkeypatch.setattr(store, "_desktop_keyring", lambda: SlowKeyring())
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _: store.storage_backend(), range(16)))
    assert results == ["keyring"] * 16
    assert len(probes) == 1


@pytest.mark.parametrize("mode", [0o700, 0o750, 0o755, 0o770, 0o707, 0o777])
def test_shared_custody_requires_an_owned_parent_without_shared_write(tmp_path, mode):
    parent = tmp_path / "parent"
    parent.mkdir()
    parent.chmod(mode)
    store = CustodyStore(parent / "custody")
    if mode & 0o022:
        with pytest.raises(CustodyError, match="parent"):
            store.save("add", labels(), values("shared-key"))
        assert not store.directory.exists()
    else:
        store.save("add", labels(), values("shared-key"))
        assert store.directory.stat().st_mode & 0o777 == 0o700
        assert store.get_secret(labels()["ref_id"]) == values("shared-key")


def test_paths_resolve_shared_custody_without_following_aliases(tmp_path, monkeypatch):
    active = tmp_path / "zero"
    active.mkdir()
    external = tmp_path / "shared"
    alias = tmp_path / "alias"
    alias.symlink_to(external, target_is_directory=True)
    monkeypatch.setenv(paths.HOME_ENV, str(active))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(paths.CUSTODY_DIR_ENV, "unused/../alias")
    assert paths.custody_dir() == alias
    assert paths.Paths().custody == alias
    assert paths.Paths(active).custody == alias
    assert paths.Paths(tmp_path / "other").custody == tmp_path / "other" / "custody"
    assert paths.custody_dir(active) == active / "custody"
    assert paths.custody_locks_dir() == alias / "locks"
    external.mkdir(mode=0o700)
    with pytest.raises(CustodyError):
        CustodyStore().save("add", labels(), values("never-saved"))
    monkeypatch.setenv(paths.CUSTODY_DIR_ENV, str(external))
    assert CustodyStore().directory == external


def test_shared_persistent_path_uses_the_desktop_keyring_despite_redirected_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv(paths.HOME_ENV)
    monkeypatch.delenv("ZERO_CUSTODY_BACKEND")
    folder = Path("/var/lib/example/custody")
    keyring = object()

    def keyring_for(directory, namespace):
        assert directory == folder and namespace == "zero-auth-custody"
        return keyring

    monkeypatch.setattr("custody.store.Keyring", keyring_for)
    monkeypatch.setenv(paths.CUSTODY_DIR_ENV, str(folder))
    assert CustodyStore()._desktop_keyring() is keyring


@pytest.mark.parametrize("damage", ["symlink", "fifo", "mode", "uid", "directory_mode", "directory_symlink"])
def test_registration_lock_refuses_unsafe_paths(tmp_path, monkeypatch, damage):
    store = CustodyStore(tmp_path / "custody")
    registration = "a" * 64
    path = paths.custody_locks_dir(store.directory) / f"{registration}.lock"
    store.directory.mkdir(mode=0o700)
    outside = tmp_path / "outside"
    outside.mkdir(mode=0o700)
    if damage == "directory_symlink":
        path.parent.symlink_to(outside, target_is_directory=True)
    else:
        path.parent.mkdir(mode=0o755 if damage == "directory_mode" else 0o700)
        if damage == "symlink":
            path.symlink_to(outside / "lock")
        elif damage == "fifo":
            os.mkfifo(path, 0o600)
        elif damage in ("mode", "uid"):
            path.touch(mode=0o644 if damage == "mode" else 0o600)
            if damage == "uid":
                inode = path.stat().st_ino
                fstat = paths.files.fstat

                def foreign(fd):
                    info = fstat(fd)
                    return info if info.st_ino != inode else SimpleNamespace(
                        st_mode=info.st_mode, st_uid=os.getuid() + 1,
                    )

                monkeypatch.setattr(paths.files, "fstat", foreign)
    with pytest.raises(CustodyError):
        store.entries()
    with pytest.raises(CustodyError):
        with store.changing_registration(registration):
            pytest.fail("Acquired an unsafe custody lock")
    assert not list(outside.iterdir())


@pytest.mark.parametrize("damage", ["registry_format", "secret_format", "registry_json", "secret_json", "parts"])
def test_invalid_v3_format_json_and_parts_fail_closed(tmp_path, damage):
    store = CustodyStore(tmp_path / "custody")
    label = labels()
    store.save("add", label, values("fixture-key"))
    registry, secrets = store.directory / "auth.json", store.directory / "auth.local.json"
    path = registry if damage.startswith("registry") else secrets
    record = json.loads(path.read_bytes())
    if damage.endswith("_json"):
        path.write_text("{")
    elif damage.endswith("_format"):
        record["file_format"] = 1
        path.write_text(json.dumps(record))
    else:
        slot, = record
        record[slot] = {"different": "fixture-key"}
        path.write_text(json.dumps(record))
    with pytest.raises(CustodyError):
        store.status()
    with pytest.raises(CustodyError):
        store.get_secret(label["ref_id"])


def test_keyring_probe_does_not_hold_the_registry_writer_lock(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    keyring = MemoryKeyring()
    directory = tmp_path / "custody"
    label = labels()
    CustodyStore(directory, keyring=keyring).save("add", label, values("fixture-key"))
    started, release = Event(), Event()
    gets = []

    class SlowKeyring:
        def get(self):
            gets.append(1)
            started.set()
            assert release.wait(5)
            return keyring.value

    reader = CustodyStore(directory, keyring=SlowKeyring())

    def read_metadata():
        with reader.changing(metadata_only=True) as change:
            return change.get_entry(label["ref_id"])["label"]

    with ThreadPoolExecutor(max_workers=3) as workers:
        first = workers.submit(reader.get_secret, label["ref_id"])
        try:
            assert started.wait(3)
            second = workers.submit(reader.get_secret, label["ref_id"])
            assert workers.submit(read_metadata).result(timeout=2) == label["label"]
        finally:
            release.set()
        assert first.result() == second.result() == values("fixture-key")
    assert gets == [1]


def test_metadata_change_cannot_rebind_an_immutable_secret(tmp_path):
    store = CustodyStore(tmp_path / "custody")
    label = labels()
    store.save("add", label, values("fixture-secret"))
    ref = label["ref_id"]
    with store.changing(metadata_only=True) as change:
        rows = {ref: {**change.get_entry(ref), "url": "https://other.example.test"}}
        with pytest.raises(CustodyError, match="needs access to the secret store"):
            change.commit({**change.registry, "entries": rows})
    assert store.get_credential(ref)[0]["url"] == label["url"]


def test_app_and_device_names_are_printable_and_device_defaults_to_host(tmp_path, monkeypatch):
    monkeypatch.setenv(paths.APP_NAME_ENV, "  Example\n app  ")
    monkeypatch.setenv(paths.DEVICE_NAME_ENV, "x" * 80 + "\x7f")
    assert paths.agent_name_hint() == f"Example app ({'x' * 64})"
    monkeypatch.delenv(paths.DEVICE_NAME_ENV)
    monkeypatch.setattr(paths.socket, "gethostname", lambda: "workstation.example.test")
    assert paths.device_name() == "workstation"
    monkeypatch.setattr(paths.socket, "gethostname", lambda: "\x00.example.test")
    assert paths.device_name() == "local"
    monkeypatch.delenv(paths.APP_NAME_ENV)
    assert paths.app_name(tmp_path / ".zero-dev") == "ZERO-dev"
