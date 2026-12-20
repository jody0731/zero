"""Release discovery, detached publisher signatures and bounded downloads.

An engine pins its publisher's RSA public key. The release source (including
a test mirror) can serve bytes but cannot replace that trust anchor.
"""

import hashlib
import os
import http.client
import json
import operating_system
import re
import urllib.error
import urllib.request
from pathlib import Path

# A mirror of ZERO's releases, in place of where a copy came from
MIRROR_ENV = "ZERO_RELEASES_URL"
# A request's wait for the server's next bytes
TIMEOUT_SECONDS = 30
CHUNK_BYTES = 1 << 20
# A release's tag page, where `releases/latest` leads
TAG_PAGE = re.compile(r"/releases/tag/v(\d+(?:\.\d+)*)/?$")
VERSION = re.compile(r"(?:0|[1-9][0-9]{0,8})(?:\.(?:0|[1-9][0-9]{0,8})){2,3}")
SHA256 = re.compile(r"[0-9a-f]{64}")
# A git remote on GitHub, by https or ssh
GITHUB_REMOTE = re.compile(
    r"(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/)"
    r"([\w.-]+)/([\w.-]+?)(?:\.git)?/?$"
)


class ReleaseError(Exception):
    """A release couldn't be found, fetched or checked; the text says which."""


class NoArchive(ReleaseError):
    """The release has no archive for this machine."""


def number(version):
    """A version's numbers, to compare: (0, 7, 5, 3)."""
    if not isinstance(version, str) or not VERSION.fullmatch(version):
        raise ReleaseError(f"{version!r} is not a release version")
    return tuple(int(part) for part in version.split("."))


def machine():
    """This machine as archives name it: x86_64-linux."""
    return operating_system.archive_machine()


def archive_name(version, machine_name=None):
    return f"zero-{version}-{machine_name or machine()}.tar.gz"


def source_from_origin(url):
    """A git remote's releases on GitHub (https://github.com/OWNER/REPO);
    None for a remote anywhere else."""
    match = GITHUB_REMOTE.match(url.strip())
    if match is None:
        return None
    return f"https://github.com/{match.group(1)}/{match.group(2)}"


def source(found=None):
    """Where releases come from: the mirror ZERO_RELEASES_URL names, else
    `found` (an install's release.json, a clone's origin); None for neither."""
    place = os.environ.get(MIRROR_ENV) or found
    return place.rstrip("/") if place else None


def opened(url):
    """A response for `url`, or ReleaseError saying why not."""
    try:
        return urllib.request.urlopen(url, timeout=TIMEOUT_SECONDS)
    except urllib.error.HTTPError as error:
        if error.code == 404:
            raise ReleaseError(f"{url} isn't there") from None
        raise ReleaseError(f"{url}: HTTP {error.code}") from None
    except (urllib.error.URLError, OSError) as error:
        reason = getattr(error, "reason", error)
        raise ReleaseError(f"couldn't reach {url}: {reason}") from None


def newest(place):
    """The newest release's version, from where `<place>/releases/latest`
    leads."""
    url = f"{place}/releases/latest"
    with opened(url) as response:
        final = response.geturl()
    match = TAG_PAGE.search(final.split("?")[0])
    if match is None:
        raise ReleaseError(f"{url} led to {final}, not a release's tag")
    version = match.group(1)
    number(version)
    return version


def file_url(place, version, name):
    return f"{place}/releases/download/v{version}/{name}"


def manifest_name(version, machine_name):
    return f"zero-{version}-{machine_name}.manifest"


def read(url, limit):
    try:
        with opened(url) as response:
            data = response.read(limit + 1)
    except (OSError, http.client.HTTPException) as error:
        raise ReleaseError(f"Incomplete download from {url}.") from error
    if len(data) > limit:
        raise ReleaseError("Release metadata is too large.")
    return data


def verify(public_key, data, signature, version, machine_name):
    """Return the only files that can be requested for this version and CPU."""
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding, rsa

    number(version)
    try:
        key = serialization.load_pem_public_key(public_key.encode("ascii"))
        if not isinstance(key, rsa.RSAPublicKey) or key.key_size < 2048:
            raise ValueError
        key.verify(signature, data, padding.PKCS1v15(), hashes.SHA256())
        lines = data.decode("ascii").splitlines()
    except (InvalidSignature, ValueError, TypeError, AttributeError):
        raise ReleaseError("The release manifest signature is not valid.") from None
    if not lines or lines[0] != f"ZERO {version} {machine_name}":
        raise ReleaseError("The signed manifest names a different release or platform.")
    files = {}
    for record in lines[1:]:
        digest, _, name = record.partition("  ")
        if (not SHA256.fullmatch(digest) or name in files
                or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,200}", name)):
            raise ReleaseError("Invalid file in the release manifest.")
        files[name] = digest
    if archive_name(version, machine_name) not in files:
        raise NoArchive(f"Release {version} has no archive for this machine ({machine_name}).")
    return files


def manifest(place, version, key, machine_name=None):
    number(version)
    target = machine_name or machine()
    url = file_url(place, version, manifest_name(version, target))
    try:
        data = read(url, 65536)
    except ReleaseError as error:
        raise NoArchive(f"Release {version} has no archive for this machine ({target}): {error}") from None
    return verify(key, data, read(url + ".sig", 1024), version, target)


def fetch(place, version, folder, out=None, machine_name=None, *, key, filename=None,
          limit=1024**3, expected_digest=None):
    """Fetch one authenticated artifact atomically. Leave an incomplete download quarantined."""
    name = filename or archive_name(version, machine_name)
    records = manifest(place, version, key, machine_name)
    if name not in records:
        raise ReleaseError("The requested file is missing from the signed release manifest.")
    expected = records[name]
    if expected_digest is not None and expected != expected_digest:
        raise ReleaseError("The archive changed since the release check. Check again.")
    url = file_url(place, version, name)
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    part = folder / (name + ".part")
    digest = hashlib.sha256()
    try:
        with opened(url) as response, part.open("xb") as stream:
            size = response.headers.get("Content-Length")
            if size and (not size.isdigit() or int(size) > limit):
                raise ReleaseError(f"Invalid size for {name}.")
            if out:
                megabytes = f" ({int(size) / 1e6:.0f} MB)" if size else ""
                out(f"Fetching {name}{megabytes} from {place}.")
            got = 0
            while chunk := response.read(CHUNK_BYTES):
                got += len(chunk)
                if got > limit:
                    raise ReleaseError(f"{name} exceeds its size limit.")
                digest.update(chunk)
                stream.write(chunk)
            stream.flush()
            os.fsync(stream.fileno())
    except (OSError, http.client.HTTPException) as error:
        raise ReleaseError(f"Download of {name} stopped: {error}") from None
    if size and got != int(size):
        raise ReleaseError(f"The download of {name} stopped at {got} of {size} bytes.")
    sidecar = read(url + ".sha256", 4096)
    if digest.hexdigest() != expected or sidecar != f"{expected}  {name}\n".encode():
        raise ReleaseError(f"{name}'s sha256 differs from its signed release manifest.")
    path = folder / name
    operating_system.files.replace(part, path)
    return path


def changes(notes, old, new):
    """Sections of the signed changelog between two numeric versions."""
    low = number(old) if old else ()
    high = number(new)
    kept = []
    for section in re.split(r"(?m)^(?=## )", notes):
        heading = section.partition("\n")[0].removeprefix("## ").split()
        if (section.startswith("## ") and heading and VERSION.fullmatch(heading[0])
                and low < number(heading[0]) <= high):
            kept.append(section.strip())
    return "\n\n".join(kept)


def metadata(place, version, key):
    """One authenticated view of the engine, notes and matching desktop files."""
    machine_name = machine()
    records = manifest(place, version, key, machine_name)
    stem = f"zero-{version}-{machine_name}."
    name = stem + "json"
    if name not in records:
        raise ReleaseError("The signed release has no update metadata.")
    data = read(file_url(place, version, name), 2 << 20)
    if hashlib.sha256(data).hexdigest() != records[name]:
        raise ReleaseError("Update metadata differs from the signed manifest.")
    try:
        result = json.loads(data)
        engine = result["engine"]
        if (engine["version"] != version or engine["machine"] != machine_name
                or engine["public_key"] != key or not SHA256.fullmatch(engine["payload"])
                or not isinstance(result["notes"], str)):
            raise ValueError
    except (ValueError, AttributeError, KeyError, TypeError):
        raise ReleaseError("Invalid update metadata for this platform or publisher.") from None
    return result, records
