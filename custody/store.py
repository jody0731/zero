"""Credential metadata and machine-local secret slots."""

import errno
import hashlib
import json
import math
import os
import re
import stat
import subprocess
import tempfile
import time
from contextlib import ExitStack, contextmanager, nullcontext, suppress
from datetime import datetime
from pathlib import Path
from threading import Lock
from uuid import UUID, uuid4
from weakref import WeakValueDictionary

from cryptography.fernet import Fernet, InvalidToken

import paths
from operating_system import files, locks as file_locks
from operating_system.keyring import Keyring

FILE_FORMAT = 3
REGISTRY_FIELDS = {
    paths.FILE_FORMAT_KEY, "storage_backend", "signing_out_owner", "providers",
    "entries", "receipts", "pending_revocations", "revocable_tokens",
}
REVOCATION_FIELDS = {
    "revocation_id", "provider_id", "registration_id", "initiated_by_owner", "token_hint", "created_at",
}
REGISTRY = paths.auth_file(Path(".")).name
LOCK_FILE = paths.custody_lock_file(Path(".")).name
LOCKS_DIR = paths.custody_locks_dir(Path(".")).name
SECRET_FILES = {
    "keyring": paths.auth_sealed_file(Path(".")).name,
    "local_file": paths.auth_local_file(Path(".")).name,
}
KINDS = ("api_key", "oauth", "service_secret")
REF_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,119}")
PROVIDER_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,48}")
REGISTRATION_ID = re.compile(r"[a-f0-9]{64}")
OWNER = re.compile(r"[a-z][a-z0-9_-]{0,31}")
SLOT_ID = re.compile(r"[a-f0-9]{32}")
LABEL_TEXT = ("label", "target", "url", "username", "description")
LABEL_FIELDS = {"ref_id", "kind", "owner", "sites", "parts", *LABEL_TEXT}
ENTRY_FIELDS = LABEL_FIELDS | {"slot_id", "revision", "created_at", "updated_at"}
OAUTH_FIELDS = ENTRY_FIELDS | {"portable_identity", "auth_state"}
IDENTITY_FIELDS = {"provider", "registration_id", "client_id", "subject", "workspace_id", "agent_name_hint"}
STATE_FIELDS = {
    "account_label", "scopes", "expires_at", "refresh_at", "has_refresh", "reauthorize",
    "signing_out_generation", "disconnect_pending",
    "revocation_status", "revocation_endpoint", "revocation_error",
}
PROVIDER_FIELDS = {"ext_agent_host_id", "active_ref_id", "logout_generation"}
TOKEN_PARTS = {"access_token", "refresh_token", "id_token"}
TERMINAL_STATES = {"revoked", "local_only_forced"}
STORAGE_LABELS = {"keyring": "OS keyring", "local_file": "machine-local 0600 file"}
DIRECTORY_FLAGS = os.O_RDONLY | files.O_DIRECTORY | files.O_NOFOLLOW | files.O_NONBLOCK | files.O_CLOEXEC
READ_FLAGS = os.O_RDONLY | files.O_NOFOLLOW | files.O_NONBLOCK | files.O_CLOEXEC
_LOCKS = WeakValueDictionary()
_LOCKS_GUARD = Lock()
PROBE_TTL_SECONDS = 30.0


class CustodyError(Exception):
    """The credential store or the requested change is invalid."""


class CustodyLockedError(CustodyError):
    """The sealing key cannot open the machine-local store."""


def storage_notice_for(backend):
    if backend == "keyring":
        return "Saved encrypted on this device with the OS keyring until you delete it."
    if backend == "local_file":
        return "Saved in a machine-local 0600 file on this device until you delete it."
    raise CustodyError("Unknown credential storage backend.")


def _matches(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def check_labels(labels):
    if not isinstance(labels, dict) or labels.keys() != LABEL_FIELDS:
        raise CustodyError("Supply all credential metadata fields.")
    if not _matches(REF_ID, labels["ref_id"]) or not _matches(OWNER, labels["owner"]):
        raise CustodyError("The credential reference or owner is invalid.")
    if labels["kind"] not in KINDS or any(not isinstance(labels[key], str) for key in LABEL_TEXT):
        raise CustodyError("The credential kind or labels are invalid.")
    if not labels["label"].strip() or not labels["target"].strip():
        raise CustodyError("The credential needs a label and target.")
    sites, parts = labels["sites"], labels["parts"]
    if not isinstance(sites, list) or any(not isinstance(site, str) for site in sites):
        raise CustodyError("Credential sites must be a list of text values.")
    if (not isinstance(parts, list) or (not parts and labels["kind"] != "oauth")
            or any(not _matches(REF_ID, part) for part in parts)
            or len(set(parts)) != len(parts)):
        raise CustodyError("Credential parts must be distinct names.")


def _revision(value):
    return type(value) is int and value >= 1


def _receipt(row):
    return (isinstance(row, dict) and set(row) == {"ref_id", "slot_id", "revision"}
            and _matches(REF_ID, row["ref_id"]) and _matches(SLOT_ID, row["slot_id"])
            and _revision(row["revision"]))


def _timestamp(value):
    if not isinstance(value, str):
        return False
    try:
        return datetime.fromisoformat(value).tzinfo is not None
    except ValueError:
        return False


def _json(raw, name):
    try:
        value = json.loads(raw)
    except (ValueError, UnicodeError, RecursionError):
        raise CustodyError(f"Credential file {name} is corrupt.") from None
    return value


def _verify(fd, name, is_type, mode):
    info = files.fstat(fd)
    if not is_type(info.st_mode) or not files.private(fd, info, mode):
        raise CustodyError(f"Credential path {name} must be owned by you with mode {mode:04o}.")
    return info


def _verify_parent(fd):
    info = files.fstat(fd)
    if not stat.S_ISDIR(info.st_mode) or not files.private(fd, info):
        raise CustodyError("Credential parent must be owned by you and writable only by you.")
    return info


@contextmanager
def _file(directory, name):
    try:
        fd = files.open(name, READ_FLAGS, dir_fd=directory)
    except FileNotFoundError:
        yield None
        return
    except OSError:
        raise CustodyError(f"Cannot open credential file {name}.") from None
    try:
        _verify(fd, name, stat.S_ISREG, 0o600)
        with os.fdopen(fd, "rb", closefd=False) as stream:
            yield stream
    finally:
        files.close(fd)


def _read(directory, name):
    with _file(directory, name) as stream:
        return stream.read() if stream is not None else None


@contextmanager
def _open_locks(directory):
    try:
        locks = files.open(LOCKS_DIR, DIRECTORY_FLAGS, dir_fd=directory)
    except FileNotFoundError:
        yield None
        return
    try:
        _verify(locks, LOCKS_DIR, stat.S_ISDIR, 0o700)
        yield locks
    finally:
        files.close(locks)


def _verify_files(directory):
    for name in files.listdir(directory):
        if name == LOCKS_DIR:
            with _open_locks(directory) as locks:
                if locks is not None:
                    for lock in files.listdir(locks):
                        with _file(locks, lock):
                            pass
        else:
            with _file(directory, name):
                pass


def _write(directory, name, data):
    with _file(directory, name):
        pass
    temporary = ".tmp-" + uuid4().hex
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | files.O_NOFOLLOW | files.O_NONBLOCK | files.O_CLOEXEC
    handle = files.open(temporary, flags, 0o600, dir_fd=directory)
    try:
        with os.fdopen(handle, "wb") as stream:
            files.fchmod(stream.fileno(), 0o600)
            _verify(stream.fileno(), name, stat.S_ISREG, 0o600)
            stream.write(data)
            stream.flush()
            files.sync(stream.fileno())
        files.replace(temporary, name, src_dir_fd=directory, dst_dir_fd=directory)
        files.sync(directory)
    finally:
        with suppress(FileNotFoundError):
            files.unlink(temporary, dir_fd=directory)


def _encode(data):
    return json.dumps(data, ensure_ascii=True, allow_nan=False).encode("ascii")


def registration_id(client_id, subject, workspace_id):
    return hashlib.sha256(json.dumps([client_id, subject, workspace_id]).encode()).hexdigest()


def registration_ref(provider_id, registration_id):
    if not _matches(PROVIDER_ID, provider_id) or not _matches(REGISTRATION_ID, registration_id):
        raise CustodyError("Invalid sign-in registration reference.")
    return f"oauth:{provider_id}:{registration_id}"


def _fields(row, fields):
    return isinstance(row, dict) and row.keys() == fields


def _text_or_none(value):
    return value is None or isinstance(value, str)


def _host_id(value):
    if not isinstance(value, str):
        return False
    try:
        return UUID(value).urn == value
    except ValueError:
        return False


def _time_or_none(value):
    return value is None or (type(value) in (int, float) and 0 < value < math.inf)


def revocations_for(registry, row):
    identity = row["portable_identity"]
    return [item for item in registry["pending_revocations"]
            if item["provider_id"] == identity["provider"]
            and item["registration_id"] == identity["registration_id"]]


def queue_revocation(registry, row, slot, token_hint, owner):
    identity = row["portable_identity"]
    identifier = "rev_" + uuid4().hex
    item = {
        "revocation_id": identifier, "provider_id": identity["provider"],
        "registration_id": identity["registration_id"], "initiated_by_owner": row["owner"],
        "token_hint": token_hint, "created_at": datetime.now().astimezone().isoformat(),
    }
    # Keep each initiator when concurrent sign-outs change the current owner.
    binding = {"slot_id": slot, "signing_out_owner": owner}
    return {
        **registry, "signing_out_owner": owner,
        "pending_revocations": [*registry["pending_revocations"], item],
        "revocable_tokens": {**registry["revocable_tokens"], identifier: binding},
    }


def without_revocations(registry, completed):
    pending = [item for item in registry["pending_revocations"] if item["revocation_id"] not in completed]
    bindings = {key: value for key, value in registry["revocable_tokens"].items() if key not in completed}
    owner = bindings[pending[-1]["revocation_id"]]["signing_out_owner"] if pending else None
    return {**registry, "pending_revocations": pending, "revocable_tokens": bindings, "signing_out_owner": owner}


def _slot_bindings(registry):
    active = {
        ref: (row["slot_id"], frozenset(row["parts"]), row["kind"], row["owner"], row["target"], row["url"])
        for ref, row in registry["entries"].items() if row["slot_id"] is not None
    }
    return active, registry["pending_revocations"], registry["revocable_tokens"]


def _used_slots(registry):
    return {row["slot_id"] for row in registry["entries"].values() if row["slot_id"]} | {
        binding["slot_id"] for binding in registry["revocable_tokens"].values()
    }


def _validate_oauth(row):
    identity, state = row["portable_identity"], row["auth_state"]
    if (not _fields(identity, IDENTITY_FIELDS)
            or not all(isinstance(identity[key], str) and identity[key]
                       for key in ("client_id", "subject"))
            or not all(_text_or_none(identity[key]) for key in ("workspace_id", "agent_name_hint"))
            or identity["registration_id"] != registration_id(
                identity["client_id"], identity["subject"], identity["workspace_id"],
            )
            or row["ref_id"] != registration_ref(identity["provider"], identity["registration_id"])):
        raise CustodyError("Credential registration identity is invalid.")
    if (not _fields(state, STATE_FIELDS)
            or not isinstance(state["account_label"], str) or not state["account_label"]
            or not isinstance(state["scopes"], list)
            or any(not isinstance(scope, str) or not scope for scope in state["scopes"])
            or not all(_time_or_none(state[key]) for key in ("expires_at", "refresh_at"))
            or any(type(state[key]) is not bool for key in ("has_refresh", "reauthorize", "disconnect_pending"))
            or not all(_text_or_none(state[key]) for key in ("revocation_endpoint", "revocation_error"))
            or (state["signing_out_generation"] is not None
                and not _revision(state["signing_out_generation"]))):
        raise CustodyError("Credential sign-in state is invalid.")

    slot = row["slot_id"]
    parts = set(row["parts"])
    pending = state["disconnect_pending"]
    status = state["revocation_status"]
    if slot is not None:
        valid = (not pending and status == "active"
                 and "access_token" in parts and parts <= TOKEN_PARTS
                 and state["has_refresh"] == ("refresh_token" in parts)
                 and state["expires_at"] is not None and state["refresh_at"] is not None
                 and state["refresh_at"] <= state["expires_at"])
    elif pending:
        valid = not parts and status == "pending"
    else:
        valid = not parts and status in TERMINAL_STATES
    if not valid:
        raise CustodyError("Credential sign-in slots do not match their state.")


def _validate_entry(ref_id, row):
    if not isinstance(row, dict):
        raise CustodyError("Credential registry entry is invalid.")
    oauth = row.get("kind") == "oauth"
    if (row.keys() != (OAUTH_FIELDS if oauth else ENTRY_FIELDS)
            or row["ref_id"] != ref_id
            or not _revision(row["revision"]) or not _timestamp(row["created_at"])
            or not _timestamp(row["updated_at"])
            or (row["slot_id"] is not None and not _matches(SLOT_ID, row["slot_id"]))):
        raise CustodyError("Credential registry entry is invalid.")
    check_labels({key: row[key] for key in LABEL_FIELDS})
    if oauth:
        _validate_oauth(row)
    elif row["slot_id"] is None:
        raise CustodyError("Credential registry entry has an invalid slot.")


def _validate_registry(data):
    if (not _fields(data, REGISTRY_FIELDS)
            or type(data[paths.FILE_FORMAT_KEY]) is not int or data[paths.FILE_FORMAT_KEY] != FILE_FORMAT):
        raise CustodyError("Credential registry has an unsupported format.")
    providers, rows, receipts = data["providers"], data["entries"], data["receipts"]
    if (data["storage_backend"] not in tuple(SECRET_FILES)
            or not all(isinstance(table, dict) for table in (providers, rows, receipts))
            or not all(_receipt(row) for row in receipts.values())):
        raise CustodyError("Credential registry is invalid.")
    used = set()
    for ref_id, row in rows.items():
        _validate_entry(ref_id, row)
        if (slot := row["slot_id"]) is not None:
            if slot in used:
                raise CustodyError("Credential entries share a secret slot.")
            used.add(slot)
    _validate_revocations(data, used)
    for provider, details in providers.items():
        if (not _matches(PROVIDER_ID, provider) or not _fields(details, PROVIDER_FIELDS)
                or not _host_id(details["ext_agent_host_id"])
                or type(details["logout_generation"]) is not int or details["logout_generation"] < 0
                or not _text_or_none(details["active_ref_id"])):
            raise CustodyError("Credential sign-in provider is invalid.")
        if (active := details["active_ref_id"]) is not None:
            row = rows.get(active, {})
            if (row.get("portable_identity", {}).get("provider") != provider
                    or row["auth_state"]["disconnect_pending"]):
                raise CustodyError("The active sign-in reference is invalid.")
    for row in rows.values():
        if row["kind"] == "oauth":
            details = providers.get(row["portable_identity"]["provider"])
            generation = row["auth_state"]["signing_out_generation"]
            if details is None or (generation is not None and generation > details["logout_generation"]):
                raise CustodyError("Credential sign-in has no matching provider state.")


def _validate_revocations(data, used):
    bindings, pending = data["revocable_tokens"], data["pending_revocations"]
    owner = data["signing_out_owner"]
    if (not isinstance(bindings, dict) or not isinstance(pending, list)
            or (owner is not None and not _matches(REGISTRATION_ID, owner))
            or (pending and owner is None)):
        raise CustodyError("Invalid disconnect registry.")
    seen, queued = set(), set()
    for item in pending:
        if (not _fields(item, REVOCATION_FIELDS)
                or not _matches(PROVIDER_ID, item["provider_id"])
                or not _matches(REGISTRATION_ID, item["registration_id"])
                or not _matches(REF_ID, item["revocation_id"])
                or not item["revocation_id"].startswith("rev_")
                or item["token_hint"] not in ("access_token", "refresh_token")
                or not _timestamp(item["created_at"])):
            raise CustodyError("Invalid pending revocation.")
        key = item["revocation_id"]
        ref = registration_ref(item["provider_id"], item["registration_id"])
        row = data["entries"].get(ref)
        binding = bindings.get(key)
        if (key in seen or not row or row["kind"] != "oauth" or row["owner"] != item["initiated_by_owner"]
                or not _fields(binding, {"slot_id", "signing_out_owner"})
                or not _matches(REGISTRATION_ID, binding["signing_out_owner"])
                or not _matches(SLOT_ID, binding["slot_id"]) or binding["slot_id"] in used):
            raise CustodyError("Invalid revocation token binding.")
        used.add(binding["slot_id"])
        seen.add(key)
        queued.add(ref)
    if seen != bindings.keys() or any(
        row["auth_state"]["disconnect_pending"] and ref not in queued
        for ref, row in data["entries"].items() if row["kind"] == "oauth"
    ):
        raise CustodyError("Incomplete disconnect registry.")


def _read_registry(directory):
    raw = _read(directory, REGISTRY)
    if raw is None:
        return None
    data = _json(raw, REGISTRY)
    _validate_registry(data)
    return data


def _present_secret_file(directory, registry):
    present = []
    for name in SECRET_FILES.values():
        with _file(directory, name) as stream:
            if stream is not None:
                present.append(name)
    if not present:
        if registry and _used_slots(registry):
            raise CustodyError("Credential secret file is missing.")
        return None
    if not registry or present != [SECRET_FILES[registry["storage_backend"]]]:
        raise CustodyError("Credential files conflict with the recorded storage backend.")
    return present[0]


def _validate_slots(registry, slots):
    if not isinstance(slots, dict) or any(
        not _matches(SLOT_ID, slot) or not isinstance(values, dict) or not values
        or any(not _matches(REF_ID, part) or not isinstance(value, str) or not value
               for part, value in values.items())
        for slot, values in slots.items()
    ):
        raise CustodyError("Credential secret slots are invalid.")
    for row in registry["entries"].values():
        if (slot := row["slot_id"]) is not None and slots.get(slot, {}).keys() != set(row["parts"]):
            raise CustodyError("A saved credential is missing its secret slot or parts.")
    for item in registry["pending_revocations"]:
        slot = registry["revocable_tokens"][item["revocation_id"]]["slot_id"]
        if slots.get(slot, {}).keys() != {item["token_hint"]}:
            raise CustodyError("A pending disconnect is missing its retry token.")


def _check_change(registry, action, labels):
    if action not in ("add", "update"):
        raise CustodyError("The credential change must be add or update.")
    check_labels(labels)
    if labels["kind"] == "oauth":
        raise CustodyError("Use the sign-in flow to save this account.")
    ref_id = labels["ref_id"]
    previous = registry["entries"].get(ref_id) if registry else None
    if action == "add" and previous is not None:
        raise CustodyError(f"Credential {ref_id} already exists. Use update.")
    if action == "update" and previous is None:
        raise CustodyError(f"Credential {ref_id} is not saved. Use add.")
    if previous is not None and any(previous[key] != labels[key] for key in ("owner", "kind", "target")):
        raise CustodyError(f"Credential {ref_id} belongs to a different connection.")
    return previous


def _acquire_file_lock(directory, name, *, rollback=None):
    flags = os.O_RDWR | files.O_NOFOLLOW | files.O_CLOEXEC | files.O_NONBLOCK
    created = False
    if rollback is None:
        fd = files.open(name, flags | os.O_CREAT, 0o600, dir_fd=directory)
    else:
        try:
            fd = files.open(name, flags | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory)
            created = True
        except FileExistsError:
            fd = files.open(name, flags, dir_fd=directory)
    try:
        _verify(fd, name, stat.S_ISREG, 0o600)
        try:
            file_locks.lock(fd, blocking=rollback is None)
        except BlockingIOError:
            raise CustodyError("Another writer is updating the credential store.") from None
        if created:
            rollback.callback(file_locks.remove_new_lock, directory, name, fd)
        return fd
    except BaseException:
        files.close(fd)
        raise


def _remove_empty_directory(path):
    try:
        path.rmdir()
    except OSError as exc:
        if exc.errno not in (errno.ENOENT, errno.ENOTEMPTY, errno.EEXIST):
            raise


@contextmanager
def _locked_file(directory, name, identity):
    with _LOCKS_GUARD:
        lock = _LOCKS.setdefault(identity, Lock())
    with lock:
        fd = _acquire_file_lock(directory, name)
        try:
            yield
        finally:
            files.close(fd)


@contextmanager
def _locked_directory(directory):
    # Use a separate lock domain for first-time key creation across processes.
    file_locks.lock(directory)
    try:
        yield
    finally:
        file_locks.unlock(directory)


class CustodyStore:
    def __init__(self, custody_dir=None, *, live_custody_dir=None, keyring=None, allow_local_fallback=True):
        self.directory = paths.custody_dir() if custody_dir is None else Path(custody_dir)
        self.live_custody_dir = Path(live_custody_dir) if live_custody_dir is not None else self.directory
        self._keyring = keyring
        self._allow_local_fallback = allow_local_fallback
        self._probe_lock = Lock()
        self._probe_cache = None

    def _desktop_keyring(self):
        if self._keyring is not None:
            return self._keyring
        if os.environ.get("ZERO_CUSTODY_BACKEND") == "local_file":
            return None
        try:
            folder = self.live_custody_dir.resolve()
            passwd_home = files.account_home()
            if any(folder.is_relative_to(root) for root in (Path("/tmp"), Path(tempfile.gettempdir()).resolve())):
                return None
            if (Path.home().resolve() != passwd_home
                    and not any(os.environ.get(name) for name in (paths.HOME_ENV, paths.CUSTODY_DIR_ENV))):
                return None
        except (KeyError, OSError, RuntimeError):
            return None
        return Keyring(folder, "zero-auth-custody")

    def _probe(self, *, create=False, directory=None):
        environment = tuple(os.environ.get(name) for name in
                            ("ZERO_CUSTODY_BACKEND", paths.HOME_ENV, paths.CUSTODY_DIR_ENV, "HOME"))
        with self._probe_lock:
            cached = self._probe_cache
            if cached is not None:
                key, checked_at, backend, cipher, attempted_create = cached
                if (environment == key and time.monotonic() - checked_at < PROBE_TTL_SECONDS
                        and (not create or cipher is not None or attempted_create)):
                    return backend, cipher
            keyring = self._desktop_keyring()
            backend, cipher = "local_file", None
            if keyring is not None:
                # Probe outside the registry lock so other connections can read and fence.
                with _locked_directory(directory) if create else nullcontext():
                    try:
                        key = keyring.get()
                        if key is None and create:
                            key = Fernet.generate_key().decode("ascii")
                            keyring.set(key)
                            if keyring.get() != key:
                                raise ValueError("sealing key did not round trip")
                        cipher = Fernet(key) if key is not None else None
                        backend = "keyring"
                    except (OSError, TypeError, ValueError, subprocess.TimeoutExpired):
                        pass
            self._probe_cache = environment, time.monotonic(), backend, cipher, create
            return backend, cipher

    def _cipher(self):
        _, cipher = self._probe()
        if cipher is None:
            raise CustodyLockedError("Credential store is locked. Unlock the OS keyring.")
        return cipher

    def _initial_backend(self, directory, *, require_keyring=False):
        backend, cipher = self._probe(create=True, directory=directory)
        if backend == "local_file" and (require_keyring or not self._allow_local_fallback):
            raise CustodyLockedError("Credential store is locked. Unlock the OS keyring.")
        return backend, cipher

    @contextmanager
    def _open_directory(self, *, create=False):
        try:
            if create:
                self.directory.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            try:
                parent = files.open(self.directory.parent, DIRECTORY_FLAGS)
            except FileNotFoundError:
                yield None
                return
            try:
                _verify_parent(parent)
                try:
                    directory = files.open(self.directory.name, DIRECTORY_FLAGS, dir_fd=parent)
                except FileNotFoundError:
                    if not create:
                        yield None
                        return
                    with suppress(FileExistsError):
                        files.mkdir(self.directory.name, 0o700, dir_fd=parent)
                        files.sync(parent)
                    directory = files.open(self.directory.name, DIRECTORY_FLAGS, dir_fd=parent)
            finally:
                files.close(parent)
            try:
                info = _verify(directory, "custody", stat.S_ISDIR, 0o700)
                _verify_files(directory)
                yield directory, info
            finally:
                files.close(directory)
        except OSError:
            raise CustodyError("Cannot access the credential store.") from None

    @contextmanager
    def update_lock(self, registration_ids, *, initializing=False):
        """Exclude registry writes and exchanges already awaiting a provider response."""
        with ExitStack() as held, ExitStack() as rollback:
            if initializing:
                missing = []
                parent = self.directory
                while not parent.exists():
                    missing.append(parent)
                    parent = parent.parent
                for folder in reversed(missing):
                    with suppress(FileExistsError):
                        folder.mkdir(mode=0o700)
                        rollback.callback(_remove_empty_directory, folder)
            with self._open_directory() as opened:
                if opened is None:
                    raise CustodyError("The credential store disappeared during update.")
                directory, _ = opened
                # Keep descriptors alive for rollback without translating
                # an exception from the home publication into a custody error.
                directory = files.dup(directory)
                held.callback(files.close, directory)
                # Refresh takes registration before registry. Never wait in
                # the reverse order or we could deadlock with the token write.
                held.callback(files.close, _acquire_file_lock(directory, LOCK_FILE, rollback=rollback))
                if registration_ids:
                    with self._registration_locks(directory, rollback=rollback) as locks:
                        locks = files.dup(locks)
                        held.callback(files.close, locks)
                        for identifier in sorted(registration_ids):
                            if not _matches(REGISTRATION_ID, identifier):
                                raise CustodyError("Invalid sign-in registration reference.")
                            held.callback(files.close, _acquire_file_lock(locks, identifier + ".lock", rollback=rollback))
            yield
            rollback.pop_all()

    @contextmanager
    def _registration_locks(self, directory, *, rollback=None):
        with suppress(FileExistsError):
            files.mkdir(LOCKS_DIR, 0o700, dir_fd=directory)
            if rollback is not None:
                rollback.callback(_remove_empty_directory, self.directory / LOCKS_DIR)
            files.sync(directory)
        with _open_locks(directory) as locks:
            if locks is None:
                raise CustodyError("Credential registration locks disappeared.")
            yield locks

    @contextmanager
    def changing_registration(self, registration_id):
        if not _matches(REGISTRATION_ID, registration_id):
            raise CustodyError("Invalid sign-in registration reference.")
        with self._open_directory(create=True) as (directory, info):
            with self._registration_locks(directory) as locks:
                identity = info.st_dev, info.st_ino, registration_id
                with _locked_file(locks, registration_id + ".lock", identity):
                    yield

    def stamp(self):
        """File identities, including security-relevant changes without following links."""
        def stat_entry(directory, name):
            try:
                info = files.stat(name, dir_fd=directory, follow_symlinks=False)
            except FileNotFoundError:
                return None
            except OSError:
                raise CustodyError("Cannot inspect the credential store.") from None
            return (info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_ctime_ns,
                    info.st_mtime_ns, info.st_size)

        empty_secrets = tuple(None for _ in SECRET_FILES)
        try:
            try:
                parent = files.open(self.directory.parent, DIRECTORY_FLAGS)
            except FileNotFoundError:
                return (self.directory, None, None, None, empty_secrets)
            try:
                parent_info = _verify_parent(parent)
                parent_id = (parent_info.st_dev, parent_info.st_ino,
                             parent_info.st_mode, parent_info.st_uid)
                try:
                    directory = files.open(self.directory.name, DIRECTORY_FLAGS, dir_fd=parent)
                except FileNotFoundError:
                    return (self.directory, parent_id, None, None, empty_secrets)
            finally:
                files.close(parent)
            try:
                folder_info = _verify(directory, "custody", stat.S_ISDIR, 0o700)
                _verify_files(directory)
                folder_id = (folder_info.st_dev, folder_info.st_ino,
                             folder_info.st_mode, folder_info.st_uid)
                registry_stamp = stat_entry(directory, REGISTRY)
                secret_stamps = tuple(stat_entry(directory, name) for name in SECRET_FILES.values())
                return (self.directory, parent_id, folder_id, registry_stamp, secret_stamps)
            finally:
                files.close(directory)
        except OSError:
            raise CustodyError("Cannot inspect the credential store.") from None

    def _slots(self, directory, registry, secret_file, cipher):
        if secret_file is None:
            return {}
        raw = _read(directory, secret_file)
        if raw is None:
            raise CustodyError("Credential secret file disappeared.")
        if cipher is not None:
            try:
                raw = cipher.decrypt(raw)
            except InvalidToken:
                raise CustodyLockedError("The OS keyring cannot open the credential store.") from None
        slots = _json(raw, secret_file)
        _validate_slots(registry, slots)
        return slots

    def _snapshot(self, *, secrets=False, ref_id=None):
        with self._open_directory() as opened:
            if opened is None:
                return None, {}
            directory, _ = opened
            for _ in range(3):
                registry = _read_registry(directory)
                try:
                    secret_file = _present_secret_file(directory, registry)
                    if not secrets or secret_file is None:
                        return registry, {}
                    if ref_id is not None and (
                        registry["entries"].get(ref_id, {}).get("slot_id") is None
                    ):
                        return registry, {}
                    cipher = self._cipher() if registry["storage_backend"] == "keyring" else None
                    slots = self._slots(directory, registry, secret_file, cipher)
                except CustodyError:
                    if _read_registry(directory) == registry:
                        raise
                else:
                    if _read_registry(directory) == registry:
                        return registry, slots
        raise CustodyError("Credentials changed while being read. Try again.")

    def registry(self):
        registry, _ = self._snapshot()
        return registry

    def get_credential(self, ref_id):
        """Return one metadata row with its matching secret parts."""
        registry, slots = self._snapshot(secrets=ref_id is not None, ref_id=ref_id)
        row = registry["entries"].get(ref_id) if registry else None
        if row is None or row["slot_id"] is None:
            return None
        return row, slots[row["slot_id"]]

    def get_secret(self, ref_id):
        found = self.get_credential(ref_id)
        return found[1] if found is not None else None

    def has_receipt(self, ask_id):
        registry = self.registry()
        return registry is not None and ask_id in registry["receipts"]

    def entries(self):
        registry = self.registry()
        return registry["entries"] if registry else {}

    def storage_backend(self):
        registry = self.registry()
        return registry["storage_backend"] if registry else self._probe()[0]

    def status(self):
        summary = self.summary(check_storage=True)
        label = STORAGE_LABELS[summary["storage_backend"]]
        return f"Credential store: {summary['count']} saved ({label}).", summary["storage_backend"]

    def summary(self, *, check_storage=False):
        registry, _ = self._snapshot(secrets=check_storage)
        backend = registry["storage_backend"] if registry else self._probe()[0]
        rows = registry["entries"] if registry else {}
        return {"storage_backend": backend, "count": len(rows), "pending_disconnects": sum(
            disconnect_pending(row) for row in rows.values() if row["kind"] == "oauth"
        )}

    @contextmanager
    def changing(self, *, metadata_only=False):
        """Read and change a consistent snapshot under the registry writer lock."""
        with self._open_directory(create=True) as (directory, info):
            identity = info.st_dev, info.st_ino
            while True:
                observed = _read_registry(directory)
                backend = observed["storage_backend"] if observed else None
                try:
                    secret_file = _present_secret_file(directory, observed)
                except CustodyError:
                    if _read_registry(directory) != observed:
                        continue
                    raise
                try:
                    if metadata_only:
                        selected, cipher = backend, None
                    elif backend is None:
                        selected, cipher = self._initial_backend(directory)
                    elif backend == "keyring" and secret_file is None and not observed["entries"]:
                        # An update can establish the format before the first
                        # save. Only that first save may create a sealing key.
                        selected, cipher = self._initial_backend(directory, require_keyring=True)
                    else:
                        selected = backend
                        cipher = self._cipher() if backend == "keyring" else None
                except CustodyLockedError:
                    current = _read_registry(directory)
                    if (current["storage_backend"] if current else None) != backend:
                        continue
                    raise
                with _locked_file(directory, LOCK_FILE, identity):
                    registry = _read_registry(directory)
                    if (registry["storage_backend"] if registry else None) != backend:
                        continue
                    secret_file = _present_secret_file(directory, registry)
                    for name in files.listdir(directory):
                        if name.startswith(".tmp-"):
                            with _file(directory, name):
                                pass
                            files.unlink(name, dir_fd=directory)
                    slots = None if metadata_only else self._slots(directory, registry, secret_file, cipher)
                    yield _Change(directory, registry, slots, selected, cipher)
                    return

    def save(self, action, labels, values, *, ask_id=None):
        with self.changing() as change:
            return change.save(action, labels, values, ask_id=ask_id)

    def delete(self, ref_id, *, validate=None):
        with self.changing() as change:
            if validate is not None:
                validate(change.get_entry(ref_id))
            return change.delete(ref_id)


def provider_state(host=None):
    return {"ext_agent_host_id": host or uuid4().urn, "active_ref_id": None, "logout_generation": 0}


def _validate_values(parts, values):
    if (not isinstance(values, dict) or values.keys() != set(parts)
            or any(not isinstance(value, str) or not value for value in values.values())):
        raise CustodyError("Supply a value for every required credential part.")


def version_entry(row, previous):
    now = datetime.now().astimezone().isoformat()
    return {**row, "revision": previous["revision"] + 1 if previous else 1,
            "created_at": previous["created_at"] if previous else now, "updated_at": now}


def empty_registry(backend):
    return {paths.FILE_FORMAT_KEY: FILE_FORMAT, "storage_backend": backend,
            "signing_out_owner": None, "providers": {}, "entries": {}, "receipts": {},
            "pending_revocations": [], "revocable_tokens": {}}


class _Change:
    def __init__(self, directory, registry, slots, backend, cipher):
        self.directory = directory
        self.registry = registry
        self.slots = slots
        self.backend = backend
        self.cipher = cipher

    def prepare(self):
        if self.registry is None:
            if self.backend is None:
                raise CustodyError("Credential storage is unavailable.")
            # Record the backend before a secret file can exist.
            self.commit(empty_registry(self.backend))
        return self.registry["storage_backend"]

    def receipt(self, ask_id):
        return self.registry["receipts"].get(ask_id) if self.registry else None

    def get_entry(self, ref_id):
        return self.registry["entries"].get(ref_id) if self.registry else None

    def check(self, action, labels):
        return _check_change(self.registry, action, labels)

    def _write_slots(self, slots):
        data = _encode(slots)
        if self.cipher is not None:
            data = self.cipher.encrypt(data)
        _write(self.directory, SECRET_FILES[self.backend], data)
        self.slots = slots

    def _prune(self):
        used = _used_slots(self.registry)
        if self.slots.keys() != used:
            with suppress(CustodyError, OSError):
                self._write_slots({slot: self.slots[slot] for slot in used})

    def commit(self, registry, added_slots=None):
        _validate_registry(registry)
        if registry["storage_backend"] != self.backend:
            raise CustodyError("The credential storage backend cannot change.")
        if self.slots is None and (
            added_slots or _slot_bindings(registry) != _slot_bindings(self.registry)
        ):
            raise CustodyError("Changing secret slots needs access to the secret store.")
        try:
            data = _encode(registry)
        except (TypeError, ValueError, RecursionError):
            raise CustodyError("Credential metadata is not JSON data.") from None
        if self.slots is not None:
            if added_slots and self.slots.keys() & added_slots.keys():
                raise CustodyError("A credential secret slot already exists.")
            slots = {**self.slots, **(added_slots or {})}
            _validate_slots(registry, slots)
            # Keep old slots readable until the new registry has committed.
            if added_slots:
                self._write_slots(slots)
        if self.registry != registry:
            _write(self.directory, REGISTRY, data)
            self.registry = registry
        if self.slots is not None:
            self._prune()

    def save(self, action, labels, values, *, ask_id=None):
        if ask_id is not None and (not isinstance(ask_id, str) or not ask_id):
            raise CustodyError("The private request needs an id.")
        if ask_id is not None and (receipt := self.receipt(ask_id)) is not None:
            if labels.get("ref_id") != receipt["ref_id"]:
                raise CustodyError("This private request already saved a different credential.")
            return receipt
        previous = self.check(action, labels)
        _validate_values(labels["parts"], values)
        self.prepare()
        slot = uuid4().hex
        row = version_entry({**labels, "slot_id": slot}, previous)
        receipt = {key: row[key] for key in ("ref_id", "slot_id", "revision")}
        rows = {**self.registry["entries"], row["ref_id"]: row}
        receipts = self.registry["receipts"] if ask_id is None else {**self.registry["receipts"], ask_id: receipt}
        self.commit({**self.registry, "entries": rows, "receipts": receipts}, {slot: values})
        return receipt

    def delete(self, ref_id):
        row = self.get_entry(ref_id)
        if row is None:
            return False
        if row["kind"] == "oauth":
            raise CustodyError("Use the sign-out flow to disconnect this account.")
        rows = {key: value for key, value in self.registry["entries"].items() if key != ref_id}
        self.commit({**self.registry, "entries": rows})
        return True


def disconnect_pending(row):
    state = row["auth_state"]
    return state["disconnect_pending"] or state["signing_out_generation"] is not None


def signed_in(row):
    return row["slot_id"] is not None and not disconnect_pending(row)


def _public_entry(row, inference_ready):
    if row is None:
        return None
    public = {key: value for key, value in row.items()
              if key in LABEL_FIELDS | {"revision", "created_at", "updated_at"}}
    if row["kind"] != "oauth":
        return public
    state = row["auth_state"]
    pending = disconnect_pending(row)
    return {**public, "signed_in": signed_in(row), "inference_ready": inference_ready(row),
            "disconnect_pending": pending, "revocation_status": "pending" if pending else state["revocation_status"],
            "agent_name_hint": row["portable_identity"]["agent_name_hint"], "account_label": state["account_label"]}


class CredentialCatalog:
    """Session-facing metadata operations. Only the path and delete hook are retained."""

    __slots__ = ("_directory", "_delete", "_inference_ready")

    def __init__(self, custody_dir=None, *, delete_entry=None, inference_ready=None):
        self._directory = paths.custody_dir() if custody_dir is None else Path(custody_dir)
        self._delete = delete_entry
        self._inference_ready = inference_ready or (lambda row: False)

    def list_entries(self):
        rows = CustodyStore(self._directory).entries().values()
        return [_public_entry(row, self._inference_ready)
                for row in sorted(rows, key=lambda row: (row["owner"], row["ref_id"]))]

    def get_entry(self, ref_id):
        return _public_entry(CustodyStore(self._directory).entries().get(ref_id), self._inference_ready)

    def check(self, action, labels):
        return _check_change({"entries": CustodyStore(self._directory).entries()}, action, labels)

    def delete(self, ref_id, *, validate=None):
        if self._delete is not None:
            return self._delete(ref_id, validate=validate)
        return CustodyStore(self._directory).delete(ref_id, validate=validate)

    def storage_backend(self):
        return CustodyStore(self._directory).storage_backend()

    def storage_notice(self):
        return storage_notice_for(self.storage_backend())

    def status(self):
        return CustodyStore(self._directory).status()

    def revision_of(self, ref_id):
        row = self.get_entry(ref_id)
        return row["revision"] if row is not None else None
