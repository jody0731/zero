"""Immutable generations, one atomic selection and independent command and app owners.

Only the installation changes here. A generation's release descriptor is bound
to its file tree at staging and to the committed pointer on registration.
An interrupted copy is never counted as an installed engine.
"""

import atexit
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import tarfile
import threading
import time

from installation import releases
from operating_system import files, installation as native, locks
from operating_system.processes import running_from
from paths import (
    CODE_FOLDER, CURRENT, NAME, RELEASE_FILE, format_file, promote_file, read_bounded_inside,
    release_command, release_folder, remove_inside, sync_folder, write_whole, write_whole_inside,
)


VERSIONS = "versions"
OWNERSHIP = "generations.json"
OWNED_PREFIX = ".zero-owned-"
INCOMING = ".incoming"
TRY_SECONDS = 120
# Exercise deferred dependencies here so first use never discovers a broken install.
TRY_IMPORTS = (
    "import sys; sys.path.insert(0, sys.argv[1]); import assembly, server.main; "
    "assembly.check_integrations(); "
    "print('gil', sys._is_gil_enabled())"
)
CLI = "cli"
DESKTOP = "desktop"
# Both native dispatchers read pointer format 1. The packaged shell also
# speaks version 1 of the stdio bridge to the selected engine.
TRACKS = {CLI: 1, DESKTOP: 1}


def quiet(step):
    """Installers without a progress display still follow the same admission steps."""


class Busy(Exception):
    """A generation is occupied or a switch is in progress."""


class InstallError(Exception):
    """The selected release or an installation operation failed verification."""


@contextmanager
def exclusive(path, blocking, refusal):
    handle = files.open(path, os.O_RDWR | os.O_CREAT | files.O_NOFOLLOW, 0o600)
    try:
        try:
            locks.lock(handle, blocking=blocking)
        except BlockingIOError:
            raise Busy(refusal) from None
        yield
    finally:
        files.close(handle)


def default_folder():
    return native.default_folder()


def default_bin():
    return native.default_bin()


def digest(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def content_hash(folder, *, inventory=None):
    """Hash portable payload bytes, including the native command and runtime."""
    checksums = {} if inventory is None else inventory
    pending = [(folder, "")]
    while pending:
        base, prefix = pending.pop()
        with os.scandir(base) as entries:
            for entry in entries:
                relative = prefix + entry.name
                if entry.is_symlink() or entry.is_junction():
                    raise InstallError(f"Unexpected redirect in engine payload: {relative}")
                if entry.is_dir(follow_symlinks=False):
                    pending.append((entry.path, relative + "/"))
                elif not entry.is_file(follow_symlinks=False):
                    raise InstallError(f"Unexpected entry in engine payload: {relative}")
                elif relative != RELEASE_FILE:
                    checksums[relative] = digest(entry.path)
    value = hashlib.sha256()
    for relative in sorted(checksums):
        value.update(relative.encode("utf-8") + b"\0" + bytes.fromhex(checksums[relative]))
    return value.hexdigest()


def require_version(version):
    if not isinstance(version, str) or not releases.VERSION.fullmatch(version):
        raise InstallError("Expected a numeric release version.")
    return version


def verify_tree(folder, version, key=None):
    info = release_file(folder)
    if (info.get("version") != require_version(version)
            or info.get("machine") != releases.machine()
            or not isinstance(info.get("formats"), dict)
            or not isinstance(info.get("protocol"), int)
            or not isinstance(info.get("features"), list)
            or not info.get("public_key")
            or (key is not None and info["public_key"] != key)):
        raise InstallError(f"Wrong release, publisher or platform for ZERO {version}.")
    if info.get("payload") != content_hash(folder):
        raise InstallError(f"The engine files differ from ZERO {version}'s inventory.")
    return info


def release_file(folder):
    """A release folder's release.json, read: {} when it can't be."""
    try:
        found = json.loads((Path(folder) / RELEASE_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return found if isinstance(found, dict) else {}


def try_release(folder, version):
    """None when the release in `folder` runs as `version` with the GIL off,
    else what is wrong with it."""
    folder = Path(folder)
    try:
        said = subprocess.run(
            [str(release_command(folder)), "--version"], capture_output=True,
            text=True, timeout=TRY_SECONDS, stdin=subprocess.DEVNULL,
        )
        if said.returncode or said.stdout.split() != [NAME, version]:
            return (f"its zero --version said {said.stdout.strip()!r} "
                    f"{said.stderr.strip()[-300:]!r}, not {NAME} {version}")
        loaded = subprocess.run(
            [str(folder / native.interpreter), "-I", "-B", "-X", "utf8", "-c",
             TRY_IMPORTS, str(folder / CODE_FOLDER)],
            capture_output=True, text=True, timeout=TRY_SECONDS,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError) as error:
        return f"it didn't run: {error}"
    if loaded.returncode:
        return f"its Python couldn't load ZERO's server: {loaded.stderr[-300:]}"
    if loaded.stdout.split() != ["gil", "False"]:
        return f"its Python runs with the GIL on ({loaded.stdout.strip()})"
    return None


def pointer(generation, state):
    # Native dispatch reads the leading relative path from this canonical line.
    return json.dumps({"current": f"{VERSIONS}/{require_version(generation)}",
                       **{k: v for k, v in state.items() if k != "current"}},
                      separators=(",", ":"), ensure_ascii=False) + "\n"


def blank():
    return {"owners": {CLI: False, DESKTOP: False}, "verified": {}}


def installed():
    return store_for(release_folder())


def owners():
    store = installed()
    return (store.state() if store else blank())["owners"]


def store_for(release):
    return InstallFolder(release.parent.parent) if release and release.parent.name == VERSIONS else None


def home_stamp(home):
    try:
        return json.loads(format_file(Path(home)).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except ValueError as error:
        raise InstallError("The home format record is invalid.") from error


def check_home_formats(home, info):
    if home is not None:
        stamp = home_stamp(home)
        if stamp is not None and info["formats"] != stamp:
            raise InstallError("The installed engine does not match this home. Run zero update.")


def directory_identity(folder):
    if folder.is_symlink() or folder.is_junction() or not folder.is_dir():
        raise InstallError(f"Expected an engine directory at {folder}.")
    info = folder.stat()
    return [info.st_dev, info.st_ino, getattr(info, "st_birthtime_ns", 0)]


class InstallFolder:
    def __init__(self, path=None):
        self.path = (Path(path) if path else default_folder()).resolve()
        self.versions = self.path / VERSIONS
        self.current = self.path / CURRENT
        self.uninstalling = self.path / "uninstalling.json"
        self.lock = self.path.parent / f".{self.path.name}.install.lock"
        self.incoming = self.path / INCOMING
        self.leases = self.path / "leases"
        self.transaction = self.path / "update_transaction.json"
        self.updates = self.path / "updates"

    @property
    def identity(self):
        return hashlib.sha256(os.fsencode(os.path.normcase(str(self.path)))).hexdigest()

    def release(self, version):
        return self.versions / require_version(version)

    def state(self):
        return self._pointer_state(self.current)

    def _pointer_state(self, path):
        try:
            if path.is_symlink():
                raise InstallError("The engine pointer is a link.")
            raw = path.read_text(encoding="utf-8")
            state = json.loads(raw)
            version = require_version(state["current"].removeprefix(VERSIONS + "/"))
            if (raw != pointer(version, state) or version not in state["verified"]
                    or set(state["owners"]) != {CLI, DESKTOP}
                    or any(type(value) is not bool for value in state["owners"].values())):
                raise ValueError
            for name, checksum in state["verified"].items():
                require_version(name)
                if not releases.SHA256.fullmatch(checksum):
                    raise ValueError
            return state
        except FileNotFoundError:
            return blank()
        except (AttributeError, KeyError, ValueError, TypeError) as error:
            raise InstallError(f"Invalid engine pointer in {self.path}.") from error

    def current_version(self):
        return self.state().get("current", "").removeprefix(VERSIONS + "/") or None

    def commit(self, version, state):
        if self.current.is_symlink() or version not in state["verified"]:
            raise InstallError("The selected generation is not registered.")
        write_whole(self.current, pointer(version, state), 0o600)
        sync_folder(self.path, required=True)

    @contextmanager
    def locked(self, *, blocking=False):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # A stable sibling lock survives last-owner removal and reinstall.
        with exclusive(self.lock, blocking, f"another zero is installing or updating ZERO in {self.path}"):
            if not self.path.is_dir():
                files.mkdir(self.path, 0o700)
            for location in (self.incoming, self.versions, self.leases, self.updates, self.path / "launcher"):
                if location.is_symlink() or location.is_junction():
                    raise InstallError(f"Linked installation directory: {location}")
            yield self

    @contextmanager
    def update_lock(self, name, *, blocking=False):
        """Keep long downloads and maintenance off the short pointer lock."""
        if self.updates.is_symlink() or self.updates.is_junction():
            raise InstallError("Linked update directory.")
        self.updates.mkdir(mode=0o700, exist_ok=True)
        with exclusive(self.updates / (name + ".lock"), blocking, "Another ZERO update is in progress."):
            yield

    def sweep(self, keep=None):
        """Empty .incoming/ of what a killed switch left, less `keep` (the
        folder the running code is in, when it runs from there)."""
        if not self.incoming.is_dir():
            return
        keep = os.path.realpath(keep) + os.sep if keep else None
        for entry in self.incoming.iterdir():
            if keep and keep.startswith(os.path.realpath(entry) + os.sep):
                continue
            remove(entry)

    def scratch(self):
        """A new folder in .incoming/."""
        folder = self.incoming / secrets.token_hex(4)
        folder.mkdir(parents=True)
        return folder

    def unpack(self, archive):
        """The archive unpacked into a folder of .incoming/: its release
        folder (the archive's one top folder, holding release.json)."""
        into = self.scratch()
        try:
            with tarfile.open(archive) as tar:
                tar.extractall(into, filter="data")
        except (OSError, tarfile.TarError) as error:
            raise InstallError(f"{Path(archive).name} didn't unpack: "
                               f"{error}") from None
        found = [entry for entry in into.iterdir()]
        if len(found) != 1 or not (found[0] / RELEASE_FILE).is_file():
            raise InstallError(f"{Path(archive).name} isn't a release archive "
                               f"of ZERO (no one folder with {RELEASE_FILE})")
        return found[0]

    def copy_in(self, folder):
        """Stamp the empty runtime roots so every new file inherits its reader ACL."""
        into = self.scratch() / Path(folder).name
        into.mkdir()
        for name in ("python", CODE_FOLDER):
            (into / name).mkdir()
        native.prepare_engine(into)
        shutil.copytree(folder, into, symlinks=True, dirs_exist_ok=True)
        return into

    def checked(self, version, state=None):
        state = self.state() if state is None else state
        folder = self.release(version)
        owner = self.ownership().get(version)
        pair = self.owned_paths(version, owner) if owner else None
        if not pair or pair[0] != folder:
            raise InstallError(f"Unowned engine generation {version}.")
        data, clipped = read_bounded_inside(folder, RELEASE_FILE, 1024 * 1024)
        if clipped or hashlib.sha256(data).hexdigest() != state["verified"].get(version):
            raise InstallError(f"Unverified engine generation {version}.")
        info = json.loads(data)
        if info.get("version") != version or info.get("machine") != releases.machine():
            raise InstallError(f"Wrong release or platform for ZERO {version}.")
        return info

    def newest(self, home, *, protocol=None, features=(), version=None, verify_payload=False):
        """Routine launches trust the pinned descriptor. Recovery checks every file."""
        state = self.state()
        stamp = home_stamp(home)
        choices = sorted(state["verified"], key=releases.number, reverse=True)
        for name in choices:
            if version is not None and name != version:
                continue
            try:
                info = self.checked(name, state)
                if ((protocol is None or info["oldest"] <= protocol <= info["protocol"])
                        and set(features).issubset(info["features"])
                        and (stamp is None or info["formats"] == stamp)):
                    folder = self.release(name)
                    if verify_payload:
                        verify_tree(folder, name, info["public_key"])
                    return folder
            except (OSError, KeyError, TypeError, ValueError, InstallError):
                continue
        raise InstallError("No verified ZERO engine matches this home and protocol. Run zero update.")

    def ownership(self):
        """Directory identities survive both publication and deferred Windows moves."""
        try:
            data, clipped = read_bounded_inside(self.path, OWNERSHIP, 1024 * 1024)
            owned = json.loads(data)
            if clipped or not isinstance(owned, dict):
                raise ValueError
            for version, record in owned.items():
                require_version(version)
                identity = record["identity"]
                token = record["token"]
                if (not isinstance(identity, list) or len(identity) != 3
                        or not all(type(n) is int for n in identity)
                        or len(token) != 24 or bytes.fromhex(token).hex() != token):
                    raise ValueError
            return owned
        except FileNotFoundError:
            return {}
        except (ValueError, TypeError, KeyError, RecursionError) as error:
            raise InstallError("Invalid engine directory ownership record.") from error

    def record_ownership(self, owned):
        if owned:
            write_whole_inside(self.path, OWNERSHIP, json.dumps(owned), 0o600)
        else:
            remove_inside(self.path, OWNERSHIP)

    def owned_paths(self, version, record):
        """Return the one owned source and its reserved retirement name, or None."""
        if self.versions.is_symlink() or self.versions.is_junction():
            raise InstallError("Linked generation directory.")
        folder = self.release(version)
        removed = self.versions / (".zero-removed-" + record["token"])
        found = None
        for path in (folder, removed):
            try:
                path.lstat()
            except FileNotFoundError:
                continue
            if found or directory_identity(path) != record["identity"]:
                raise InstallError(f"Unowned engine directory at {path}.")
            # A filesystem can immediately reuse a directory inode. Once
            # detached, the reserved name itself carries the same nonce,
            # even if an interrupted recursive removal reached the marker.
            if path == folder:
                marker = path / (OWNED_PREFIX + record["token"])
                if marker.is_symlink() or marker.is_junction() or not marker.is_dir():
                    raise InstallError(f"Unowned engine directory at {path}.")
            found = path
        return (found, removed) if found else None

    def retire_generations(self, owned, versions):
        """Detach and prune in memory. The caller commits the ownership record."""
        moves = {}
        for version in versions:
            pair = self.owned_paths(version, owned[version])
            if pair:
                moves[pair[0]] = pair[1]
        if moves:
            native.retire(list(moves), lock=self.lock, pointer=self.current, moves=moves)
        # A successful handoff to a native helper is not proof of deletion.
        for version in versions:
            if not self.owned_paths(version, owned[version]):
                del owned[version]

    def place(self, folder, version, *, copy=False, trial=False, progress=quiet):
        """Record the directory before it can appear under a public version name."""
        previous = self.current_version()
        if copy:
            progress("copy")
            folder = self.copy_in(folder)
        progress("verify")
        verify_tree(folder, version, self.checked(previous)["public_key"] if previous else None)
        if trial:
            # The installed launcher acquires a lease under this same lock.
            # Test the verified private copy before it becomes a generation.
            progress("test")
            problem = try_release(folder, version)
            if problem:
                raise InstallError(f"ZERO {version} didn't run here: {problem}")
        progress("place")
        target = self.release(version)
        self.versions.mkdir(parents=True, exist_ok=True)
        if self.versions.is_symlink() or self.versions.is_junction():
            raise InstallError("Linked generation directory.")
        owned = self.ownership()
        registered = version in self.state()["verified"]
        if version in owned:
            pair = self.owned_paths(version, owned[version])
            if registered:
                if (not pair or pair[0] != target
                        or digest(target / RELEASE_FILE) != digest(folder / RELEASE_FILE)
                        or content_hash(target) != release_file(folder)["payload"]):
                    raise InstallError(f"Conflicting engine payload for ZERO {version}.")
                return target
            if self.transaction.exists() or self.occupied(version) or target == release_folder():
                raise Busy("An uncommitted engine is still in use.")
            self.retire_generations(owned, [version])
            self.record_ownership(owned)
            if version in owned:
                raise Busy("The previous installation is still closing.")
        if registered or target.exists() or target.is_symlink() or target.is_junction():
            raise InstallError(f"Unowned engine directory at {target}.")
        if not copy:
            native.prepare_engine(folder)
        token = secrets.token_hex(12)
        # The empty directory tags this installation without adding or
        # excluding any file from the verified release payload.
        (folder / (OWNED_PREFIX + token)).mkdir(mode=0o700)
        sync_folder(folder, required=True)
        owned[version] = dict(identity=directory_identity(folder), token=token)
        self.record_ownership(owned)
        files.replace(folder, target)
        sync_folder(self.versions, required=True)
        return target

    def switch(self, version, state=None):
        state = self.state() if state is None else state
        state["verified"][version] = digest(self.release(version) / RELEASE_FILE)
        self.commit(version, state)

    def command(self, version, directory, registered):
        """A stable dispatcher plus its relative store location, never a bundle link."""
        command = Path(directory).absolute() / native.command
        entry = command.with_name("zero.store")
        try:
            relative = os.path.relpath(self.path, command.parent)
        except ValueError:
            relative = str(self.path)
        if "\n" in relative or "\r" in relative:
            raise InstallError("The installation path contains a line break.")
        if entry.is_symlink() or command.is_symlink():
            raise InstallError(f"Refusing to replace a linked command at {command}.")
        if command.exists() or entry.exists():
            if (not entry.is_file() or entry.read_text(encoding="utf-8") != relative + "\n"
                    or not command.is_file()
                    or digest(command) != (registered or digest(release_command(self.release(version))))):
                raise InstallError(f"A different command is installed at {command}.")
        else:
            write_whole(entry, relative + "\n")
            try:
                write_whole(command, release_command(self.release(version)).read_bytes(),
                            0o755, force_mode=True)
            except BaseException:
                entry.unlink(missing_ok=True)
                raise
        return command

    def desktop_engine(self, source, shell, home, *, progress=quiet):
        """An unchanged shell can attach to its registered engine without reinstalling."""
        with self.locked(blocking=True):
            state = self.state()
            if (state["owners"][DESKTOP] and state.get("shell") == shell
                    and not self.transaction.exists() and not self.uninstalling.exists()):
                current = state["current"].removeprefix(VERSIONS + "/")
                info = self.checked(current, state)
                if release_file(source)["public_key"] != info["public_key"]:
                    raise InstallError("The release publisher differs from the installed engine.")
                check_home_formats(home, info)
                return self.release(current)
        return self.register(source, DESKTOP, desktop=shell, home=home, progress=progress)

    def register(self, source, owner, *, bin_folder=None, desktop=None, home=None, progress=quiet):
        """Install either entry point. An older shell can reuse a newer engine."""
        source = Path(source).resolve()
        info = release_file(source)
        version = require_version(info.get("version"))
        if owner not in (CLI, DESKTOP) or (owner == DESKTOP and not desktop):
            raise InstallError("Unknown installation owner.")
        location = Path(bin_folder or default_bin()).resolve()
        if owner == CLI and any(location.is_relative_to(p) for p in (
            self.versions, self.incoming, self.leases, self.updates, self.path / "launcher",
        )):
            raise InstallError("Choose a command folder outside the private engine directories.")
        with self.locked(blocking=True):
            if self.transaction.exists():
                raise Busy("An engine update is in progress.")
            if self.uninstalling.exists(follow_symlinks=False):
                self._remove_command(resuming=True)
            state = self.state()
            self.sweep()
            previous = self.current_version()
            chosen = previous
            if previous and self.checked(previous, state)["public_key"] != info["public_key"]:
                raise InstallError("The release publisher differs from the installed engine.")
            selected = info
            if previous:
                progress("verify")
                selected = verify_tree(self.release(previous), previous, info["public_key"])
                if source != self.release(previous).resolve():
                    verify_tree(source, version, selected["public_key"])
            if version in state["verified"]:
                self.checked(version, state)
                if state["verified"][version] != digest(source / RELEASE_FILE):
                    raise InstallError(f"Conflicting engine payload for ZERO {version}.")
            elif not previous:
                self.place(source, version, copy=True, trial=True, progress=progress)
                chosen = version
                selected = release_file(self.release(chosen))
            # Desktop home admission consumes this registration's verification
            # under the same pointer lock. No trust carries over to a later call.
            progress("register")
            check_home_formats(home, selected)
            # Registering another track never advances an existing generation.
            # Only the coordinator admits and commits a different engine.
            original = state.get("command")
            if owner == CLI and original and Path(original) != location / native.command:
                raise InstallError("Uninstall the existing command before changing its PATH folder.")
            created = []
            try:
                def install(directory, field):
                    command = directory / native.command
                    exists = command.exists()
                    self.command(chosen, directory, state.get(field))
                    if not exists:
                        created.append(command)
                    state[field] = digest(command)
                    return command

                install(self.path / "launcher", "launcher_sha256")
                if owner == CLI:
                    command = install(location, "command_sha256")
                    state["command"] = str(command)
                    if not original:
                        state["path_entries"] = (native.add_to_path(location, write_whole)
                                                 if bin_folder is None else [])
                else:
                    state["shell"] = desktop
                state["owners"][owner] = True
                self.switch(chosen, state)
            except BaseException:
                # A failed directory sync may follow a successful pointer rename.
                if self.current_version() != chosen or self.state() != json.loads(pointer(chosen, state)):
                    if owner == CLI and not original and state.get("path_entries"):
                        native.remove_from_path(location, state["path_entries"], write_whole)
                    for command in created:
                        command.unlink(missing_ok=True)
                        command.with_name("zero.store").unlink(missing_ok=True)
                raise
            self.sweep()
        return self.release(chosen)

    def occupied(self, version):
        for entry in (self.leases / version).glob("*.lease"):
            if entry.name.startswith(f"{os.getpid()}-"):
                continue
            try:
                handle = files.open(entry, os.O_RDWR | files.O_NOFOLLOW)
            except FileNotFoundError:
                continue
            try:
                locks.lock(handle, blocking=False)
            except BlockingIOError:
                return True
            finally:
                files.close(handle)
            entry.unlink(missing_ok=True)
        return running_from(self.release(version)) != []

    def prune_downloads(self, *, replacement=None):
        """Only the download lock owner can distinguish a dead staging directory."""
        shell = self.state().get("shell", {}).get("version")
        for path in self.updates.glob("package-*"):
            if path.is_dir() and not path.is_symlink() and not path.is_junction():
                shutil.rmtree(path)
        for extension in ("dmg", "deb"):
            suffix = f"-{releases.machine()}.{extension}"
            for path in self.updates.glob(f"zero-*{suffix}"):
                version = path.name[5:-len(suffix)]
                if not releases.VERSION.fullmatch(version) or not path.is_file():
                    continue
                if ((shell and releases.number(version) <= releases.number(shell))
                        or (replacement and releases.number(version) < releases.number(replacement))):
                    path.unlink(missing_ok=True)

    def tidy(self, keep, *, committed=False):
        if self.uninstalling.exists() or (self.transaction.exists() and not committed):
            return
        state = self.state()
        try:
            with self.update_lock("download"):
                self.prune_downloads()
        except Busy:
            pass
        active, current = release_folder(), self.current_version()
        owned = self.ownership()
        retired = []
        for name, record in owned.items():
            if (name in keep or self.release(name) == active or name == current
                    or self.occupied(name)):
                continue
            self.owned_paths(name, record)
            state["verified"].pop(name, None)
            retired.append(name)
        if retired:
            # Eligibility ends before deletion. Ownership ends after deletion.
            if current:
                self.commit(current, state)
            self.retire_generations(owned, retired)
            self.record_ownership(owned)

    def collect_pending(self):
        """Installed clients can outlive the engine switch, especially a TUI."""
        if self.transaction.exists():
            return
        if (set(self.ownership()) != {self.current_version()}
                or any(self.updates.glob("package-*")) or any(self.updates.glob("zero-*"))):
            self.tidy(set())

    def add(self, unpacked, version, out=print):
        previous = self.current_version()
        self.place(unpacked, version, trial=True)
        self.switch(version)
        self.tidy({version, previous})
        self.sweep()

    def _remove_command(self, *, resuming, disable=None, retire_listener=None):
        """Run under the installation lock. Only the final owner retires the store."""
        if resuming and self.current.exists(follow_symlinks=False):
            raise InstallError("Conflicting installation and uninstall records.")
        state = self._pointer_state(self.uninstalling if resuming else self.current)
        if (not state["owners"][CLI] or self.transaction.exists()
                or (resuming and state["owners"][DESKTOP])):
            raise InstallError("No removable command in this installation.")
        if not resuming:
            self.checked(self.current_version(), state)
        command = Path(state["command"])
        link = command.with_name("zero.store")
        if (command.name != native.command or command.is_symlink() or link.is_symlink()
                or ((not resuming or command.exists()) and digest(command) != state["command_sha256"])
                or ((not resuming or link.exists())
                    and (command.parent / link.read_text(encoding="utf-8").strip()).resolve() != self.path)):
            raise InstallError("The registered command has changed. Left the installation untouched.")
        owned = self.ownership()
        if not state["verified"].keys() <= owned.keys():
            raise InstallError("Missing engine directory ownership. Left the installation untouched.")
        for name, record in owned.items():
            self.owned_paths(name, record)
        if not resuming and retire_listener:
            retire_listener()
        # Both sockets close before the final process leases are released.
        deadline = time.monotonic() + 1
        while any(self.occupied(version) for version in owned):
            if time.monotonic() >= deadline:
                raise Busy("A ZERO process is still running. Close it and run zero server stop first.")
            time.sleep(0.05)
        if not resuming:
            disable()
            native.remove_from_path(command.parent, state["path_entries"], write_whole)
            if state["owners"][DESKTOP]:
                state["owners"][CLI] = False
                for key in ("command", "command_sha256", "path_entries"):
                    state.pop(key, None)
                self.commit(self.current_version(), state)
                native.retire([command, link], lock=self.lock, pointer=self.current)
                return
            # Withdraw launch eligibility and retain the complete registration
            # in one rename before any generation can leave its numeric path.
            promote_file(self.current, self.uninstalling)
        else:
            # A visible rename can survive a failed directory sync. Establish
            # durability before either recovery entry point retires files.
            sync_folder(self.path, required=True)
        self.retire_generations(owned, list(owned))
        native.retire([command, link, self.path / "launcher", self.incoming, self.leases, self.updates],
                      lock=self.lock, pointer=self.current)
        # A retry can validate every generation until the registration is gone.
        remove_inside(self.path, self.uninstalling.name)
        self.record_ownership(owned)

    def uninstall(self, disable, *, retire_listener=None):
        """Validate every owned path and live lease before changing the system."""
        with self.locked():
            self._remove_command(resuming=self.uninstalling.exists(follow_symlinks=False),
                                 disable=disable, retire_listener=retire_listener)
            for folder in (self.versions, self.path / "bin", self.path):
                try:
                    folder.rmdir()
                except OSError:
                    pass


def remove(path):
    path = Path(path)
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path, ignore_errors=True)
    else:
        path.unlink(missing_ok=True)


def is_release_folder_in(folder, install):
    return Path(folder).resolve().parent == install.versions


_process_lock = threading.Lock()
_handles = {}


def hold_engine(folder=None):
    """One process-owned descriptor across CLI, server, door and stdio entries."""
    generation = folder or release_folder()
    store = store_for(generation)
    if store is None:
        return
    with _process_lock:
        if generation in _handles:
            return
        with store.locked(blocking=True):
            _claim(store, generation)
            try:
                store.collect_pending()
            except (InstallError, OSError):
                # The engine is admitted. Retry cleanup on a later entry.
                pass


def _claim(store, generation):
    root = store.leases / require_version(generation.name)
    root.mkdir(parents=True, exist_ok=True)
    lease = root / f"{os.getpid()}-{secrets.token_hex(8)}.lease"
    handle = files.open(lease, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        locks.lock(handle)
        store.checked(generation.name)
    except BaseException:
        files.close(handle)
        lease.unlink(missing_ok=True)
        raise
    _handles[generation] = handle
    @atexit.register
    def release():
        files.close(handle)
        try:
            lease.unlink(missing_ok=True)
        except OSError:
            pass
