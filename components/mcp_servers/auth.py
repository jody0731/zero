"""MCP server credential resolution (${VAR} in Custody) and OAuth 2.1 lifecycle.

Secrets are resolved strictly at connection/send time and never stored on
long-lived McpServers or Server objects, mcp_servers.toml, or schema caches.
"""

import asyncio
import hashlib
import json
import os
import re
import shutil
import time
from dataclasses import dataclass
from urllib.parse import urlsplit

import httpx2

import paths
from components.mcp_servers import listed
from custody import AuthKernel, AuthProvider, CustodyError, CustodyStore, SignInError, oauth
from custody.store import disconnect_pending, signed_in

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})
CLIENT_ID_PATTERN = re.compile(r"[!-~]{1,512}")
PRINTABLE_URL_PATTERN = re.compile(r"[!-~]+")
RESOURCE_METADATA_PARAM = re.compile(r'resource_metadata="([^"]+)"')
FORBIDDEN_SECRET_CHARS = ("\r", "\n", "\x00")
MAX_SYMLINK_HOPS = 40
# Match RFC 7230 / h11 HTTP/1.1 header syntax without leading/trailing whitespace or control bytes.
HEADER_NAME_PATTERN = re.compile(rb"[-!#$%&'*+.^_`|~0-9a-zA-Z]+")
HEADER_VALUE_PATTERN = re.compile(
    rb"(?:[^\x00-\x1f\x7f\s]+(?:[ \t]+[^\x00-\x1f\x7f\s]+)*)?"
)
CONTENT_LENGTH_PATTERN = re.compile(rb"[0-9]{1,20}")


class McpAuthError(Exception):
    """An MCP credential or OAuth error safe to show without leaking secrets."""


@dataclass(frozen=True)
class DiscoveredOAuth:
    """Validated OAuth 2.1 endpoints discovered for one remote MCP server."""

    issuer: str
    discovery_url: str
    endpoints: dict[str, str]
    registration_endpoint: str | None = None
    scopes: tuple[str, ...] = ()


def credential_ref(server_name):
    """The Custody ref_id for one MCP server's ${VAR} secrets."""
    return f"mcp:{server_name}"


def provider_id(server_name, resource_url):
    """The resource-scoped Custody OAuth provider_id for one `(server_name, resource_url)`."""
    digest = hashlib.sha256(
        json.dumps([server_name, resource_url]).encode("utf-8")
    ).hexdigest()[:32]
    return f"mcp_{digest}"


def _canonical_parent_path(path):
    anchored = (
        path
        if os.path.isabs(path)
        else os.path.join(os.path.realpath(os.getcwd()), path)
    )
    trimmed = anchored.rstrip(os.sep) or os.sep
    parent, leaf = os.path.split(trimmed)
    if not leaf or leaf in (".", ".."):
        return os.path.realpath(anchored)
    return os.path.join(os.path.realpath(parent), leaf)


def _symlink_hop_chain(path):
    """Walk symlink hops from `path` with canonicalized parent dirs and loop protection."""
    if not path:
        return []
    chain = []
    current = _canonical_parent_path(path)
    seen = set()
    while len(chain) < MAX_SYMLINK_HOPS and current not in seen and os.path.islink(current):
        seen.add(current)
        try:
            raw_target = os.readlink(current)
        except OSError:
            break
        if os.path.isabs(raw_target):
            next_path = raw_target
        else:
            next_path = os.path.join(os.path.dirname(current), raw_target)
        canonical_next = _canonical_parent_path(next_path)
        chain.append(canonical_next)
        current = canonical_next
    return chain


def locate_stdio_command(entry):
    """Locate the configured stdio command with canonical parent dir and preserved leaf."""
    command = entry.command or ""
    if not command:
        return ""
    base_dir = os.path.realpath(entry.cwd) if entry.cwd else os.path.realpath(os.getcwd())
    if "/" in command or (os.sep != "/" and os.sep in command):
        candidate = (
            command if os.path.isabs(command) else os.path.join(base_dir, command)
        )
        return _canonical_parent_path(candidate) if os.path.exists(candidate) else ""
    env = entry.env or {}
    if ("PATH" in env and isinstance(env["PATH"], str)
            and not listed.VAR_PATTERN.search(env["PATH"])):
        raw_path = env["PATH"]
    else:
        raw_path = os.environ.get("PATH", os.defpath)
    segments = [
        base_dir
        if part == ""
        else (part if os.path.isabs(part) else os.path.join(base_dir, part))
        for part in raw_path.split(os.pathsep)
    ]
    found = shutil.which(command, path=os.pathsep.join(segments))
    return _canonical_parent_path(found) if found else ""


def command_problem(entry):
    """Check the executable in the configured working folder without launching it."""
    if entry.command:
        command = locate_stdio_command(entry)
        if not os.path.isfile(command) or not os.access(command, os.X_OK):
            return f"MCP server {entry.name}: its command, {entry.command}, isn't found on this machine"
    return None


def _resolve_stdio_command(entry):
    located = locate_stdio_command(entry)
    return os.path.realpath(located) if located else ""


def recipient_url(entry, *, located_command=None):
    """Canonical credential binding URL for a remote or local stdio MCP server."""
    if entry.url:
        return entry.url
    located = locate_stdio_command(entry) if located_command is None else located_command
    payload = {
        "command": entry.command,
        "located_command": located,
        "resolved_command": os.path.realpath(located) if located else "",
        "symlink_chain": _symlink_hop_chain(located),
        "args": list(entry.args),
        "cwd": os.path.realpath(entry.cwd) if entry.cwd else "",
        "sandboxed": bool(entry.sandboxed),
        "env": sorted((entry.env or {}).items()),
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    digest = hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:24]
    return f"stdio:{entry.name}:{digest}"


def check_secret_value(value):
    """Validate one MCP secret value: non-empty string with no CR, LF, or NUL."""
    if not isinstance(value, str) or not value:
        raise McpAuthError("Secret value must be a non-empty string.")
    if any(ch in value for ch in FORBIDDEN_SECRET_CHARS):
        raise McpAuthError("Secret value must be a single line without NUL bytes.")
    return value


def _validate_headers(server_name, headers):
    """Validate HTTP/1.1 header names and values as strict ASCII without leaking values."""
    for name, value in (headers or {}).items():
        if not isinstance(name, str) or not isinstance(value, str):
            raise McpAuthError(
                f"MCP server {server_name} header {name!r} has invalid HTTP header syntax."
            )
        try:
            name_bytes = name.encode("ascii")
            value_bytes = value.encode("ascii")
            if (HEADER_NAME_PATTERN.fullmatch(name_bytes) is None
                    or HEADER_VALUE_PATTERN.fullmatch(value_bytes) is None):
                raise ValueError("invalid header syntax")
            if (name_bytes.lower() == b"content-length"
                    and CONTENT_LENGTH_PATTERN.fullmatch(value_bytes) is None):
                raise ValueError("invalid content-length")
            httpx2.Headers([(name, value)])
        except Exception:
            raise McpAuthError(
                f"MCP server {server_name} header {name!r} has invalid HTTP header syntax."
            ) from None


def _is_loopback_http(parts):
    return parts.scheme.lower() == "http" and (parts.hostname or "").lower() in LOOPBACK_HOSTS


def _origin(parts):
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()
    try:
        port = parts.port
    except ValueError:
        raise McpAuthError("OAuth discovery included an invalid URL.") from None
    if port is None:
        port = 443 if scheme == "https" else 80 if scheme == "http" else None
    return scheme, host, port


def check_secret_transport_url(entry):
    """Require https or loopback http whenever managed ${VAR} secrets go in HTTP headers."""
    if not entry.url or not listed.header_referenced_vars(entry):
        return
    try:
        parts = urlsplit(entry.url)
    except ValueError:
        raise McpAuthError(f"MCP server {entry.name} has an invalid URL.") from None
    if parts.scheme.lower() == "https" or _is_loopback_http(parts):
        return
    raise McpAuthError(
        f"MCP server {entry.name} must use https (or loopback http) to send managed header credentials."
    )


def is_oauth_ready(row, *, expected_url=None, expected_issuer=None):
    """Whether a saved MCP OAuth credential row is currently usable."""
    if row is None or not signed_in(row):
        return False
    if expected_url is not None:
        identity = row.get("portable_identity") or {}
        if row.get("url") != expected_url:
            return False
        subject = identity.get("subject")
        if expected_issuer is not None:
            if subject != oauth.resource_subject(expected_issuer, expected_url):
                return False
        else:
            parsed = oauth.parse_resource_subject(subject)
            if parsed is None or parsed[1] != expected_url:
                return False
    state = row["auth_state"]
    if state["reauthorize"]:
        return False
    if not state["has_refresh"]:
        expires_at = state.get("expires_at")
        return expires_at is not None and time.time() < expires_at
    return True


def resolve_entry_launch(custody_dir, entry):
    """Resolve ${VAR} secrets and the single validated stdio launch command."""
    needed = listed.referenced_vars(entry)
    if not needed:
        resolved_headers = dict(entry.headers)
        _validate_headers(entry.name, resolved_headers)
        return dict(entry.env), resolved_headers, entry.command
    check_secret_transport_url(entry)
    located = None
    if not entry.url:
        located = locate_stdio_command(entry)
        if not located:
            raise McpAuthError(
                f"MCP server {entry.name} command {entry.command!r} "
                "could not be resolved."
            )
    ref = credential_ref(entry.name)
    try:
        found = CustodyStore(custody_dir).get_credential(ref)
    except CustodyError as error:
        raise McpAuthError(str(error)) from None
    expected_url = recipient_url(entry, located_command=located)
    if found is None:
        secret = None
    else:
        row, secret = found
        if (row.get("owner") != "mcp"
                or row.get("target") != entry.name
                or row.get("kind") != "service_secret"
                or row.get("url") != expected_url):
            raise McpAuthError(
                f"Saved credential {ref} does not match MCP server {entry.name}'s current configuration."
            )
    for var in sorted(needed):
        value = secret.get(var) if isinstance(secret, dict) else None
        if not isinstance(value, str) or not value:
            raise McpAuthError(
                f"MCP server {entry.name} needs credential {var} saved for {ref} "
                f"(use the credentials tool or zero mcp secret set {entry.name} {var})"
            )
        check_secret_value(value)

    def replace(match):
        return secret[match.group(1)]

    resolved_env = {
        key: listed.VAR_PATTERN.sub(replace, value)
        for key, value in entry.env.items()
    }
    resolved_headers = {
        key: listed.VAR_PATTERN.sub(replace, value)
        for key, value in entry.headers.items()
    }
    _validate_headers(entry.name, resolved_headers)
    return resolved_env, resolved_headers, (located if not entry.url else entry.command)


def resolve_entry_secrets(custody_dir, entry):
    """Expand ${VAR} placeholders in entry.env and entry.headers from Custody.

    Performs zero Custody I/O when no placeholders are referenced.
    """
    resolved_env, resolved_headers, _ = resolve_entry_launch(custody_dir, entry)
    return resolved_env, resolved_headers


def save_secret_var(custody_dir, entry, var_name, value):
    """Merge one ${VAR} secret into CustodyStore for `entry` without returning it."""
    referenced = listed.referenced_vars(entry)
    if var_name not in referenced:
        raise McpAuthError(
            f"MCP server {entry.name} does not reference ${{{var_name}}}."
        )
    if var_name in listed.header_referenced_vars(entry):
        check_secret_transport_url(entry)
    check_secret_value(value)
    ref = credential_ref(entry.name)
    url = recipient_url(entry)
    host = None
    if entry.url:
        try:
            host = urlsplit(entry.url).hostname
        except ValueError:
            raise McpAuthError(f"MCP server {entry.name} has an invalid URL.") from None
    sites = [host] if host else []
    store = CustodyStore(custody_dir)
    try:
        with store.changing() as change:
            previous = change.get_entry(ref)
            if previous is not None:
                if (previous.get("owner") != "mcp"
                        or previous.get("target") != entry.name
                        or previous.get("kind") != "service_secret"):
                    raise McpAuthError(
                        f"Credential reference {ref} belongs to another connection."
                    )
            existing = (
                dict(change.slots[previous["slot_id"]])
                if (previous is not None and previous.get("slot_id")
                    and previous.get("url") == url)
                else {}
            )
            merged = {**existing, var_name: value}
            parts = sorted(merged)
            labels = {
                "ref_id": ref,
                "kind": "service_secret",
                "owner": "mcp",
                "target": entry.name,
                "label": f"MCP server {entry.name}",
                "url": url,
                "sites": sites,
                "username": "",
                "description": f"Secrets for MCP server {entry.name}",
                "parts": parts,
            }
            action = "update" if previous is not None else "add"
            change.save(action, labels, merged)
    except CustodyError as error:
        raise McpAuthError(str(error)) from None
    return {"ref_id": ref, "parts": parts}


def _validate_url(url, *, allow_loopback_http, required_origin=None, allow_query=False):
    if not isinstance(url, str) or not url or not PRINTABLE_URL_PATTERN.fullmatch(url):
        raise McpAuthError("OAuth discovery included an invalid URL.")
    try:
        parsed = urlsplit(url)
        _ = parsed.port
    except ValueError:
        raise McpAuthError("OAuth discovery included an invalid URL.") from None
    scheme_ok = parsed.scheme.lower() == "https" or (
        allow_loopback_http and _is_loopback_http(parsed)
    )
    if (not scheme_ok or not parsed.hostname or parsed.username is not None
            or parsed.password is not None or parsed.fragment
            or (not allow_query and parsed.query)):
        raise McpAuthError("OAuth discovery included an untrusted URL.")
    if any(part in (".", "..") for part in parsed.path.split("/")):
        raise McpAuthError("OAuth discovery included an untrusted URL path.")
    if required_origin is not None and _origin(parsed) != required_origin:
        raise McpAuthError("OAuth discovery endpoint did not match its issuer origin.")
    return parsed


def _get_json(client, url):
    try:
        response = client.get(url)
    except httpx2.RequestError:
        return None
    if response.status_code != 200:
        return None
    try:
        body = response.json()
    except (ValueError, RecursionError):
        return None
    return body if isinstance(body, dict) else None


def _probe_resource_metadata_url(client, resource_url, *, allow_loopback_http):
    try:
        response = client.get(resource_url)
    except httpx2.RequestError:
        return None
    if response.status_code != 401:
        return None
    header = response.headers.get("www-authenticate", "")
    match = RESOURCE_METADATA_PARAM.search(header)
    if not match:
        return None
    candidate = match.group(1)
    try:
        _validate_url(candidate, allow_loopback_http=allow_loopback_http)
    except McpAuthError:
        return None
    return candidate


def discover_oauth(entry, *, transport=None, resource_metadata_url=None):
    """Discover RFC 9728 Protected Resource Metadata and RFC 8414 AS metadata."""
    if not entry.url:
        raise McpAuthError(f"MCP server {entry.name} needs a URL for OAuth.")
    resource_parts = _validate_url(entry.url, allow_loopback_http=True, allow_query=True)
    allow_loopback = _is_loopback_http(resource_parts)
    origin = f"{resource_parts.scheme}://{resource_parts.netloc}"
    resource_path = resource_parts.path.rstrip("/")

    prm_candidates = []
    if resource_metadata_url:
        _validate_url(resource_metadata_url, allow_loopback_http=allow_loopback)
        prm_candidates.append(resource_metadata_url)
    if resource_path:
        prm_candidates.append(f"{origin}/.well-known/oauth-protected-resource{resource_path}")
    prm_candidates.append(f"{origin}/.well-known/oauth-protected-resource")

    with httpx2.Client(
        timeout=oauth.HTTP_SECONDS,
        follow_redirects=False,
        trust_env=transport is None,
        transport=transport,
    ) as client:
        prm = None
        for url in prm_candidates:
            prm = _get_json(client, url)
            if prm is not None:
                break
        if prm is None and not resource_metadata_url:
            hinted = _probe_resource_metadata_url(
                client, entry.url, allow_loopback_http=allow_loopback,
            )
            if hinted:
                prm = _get_json(client, hinted)

        issuer = None
        if prm is not None:
            if "resource" in prm and prm["resource"] is not None:
                prm_resource = prm["resource"]
                if (not isinstance(prm_resource, str)
                        or prm_resource.rstrip("/") != entry.url.rstrip("/")):
                    raise McpAuthError(
                        f"OAuth resource metadata for MCP server {entry.name} named another resource."
                    )
            auth_servers = prm.get("authorization_servers")
            if (isinstance(auth_servers, list) and auth_servers
                    and isinstance(auth_servers[0], str) and auth_servers[0]):
                issuer = auth_servers[0]
        if issuer is None:
            issuer = origin

        issuer_parts = _validate_url(issuer, allow_loopback_http=allow_loopback)
        issuer_origin = f"{issuer_parts.scheme}://{issuer_parts.netloc}"
        issuer_path = issuer_parts.path.rstrip("/")
        issuer_base = issuer.rstrip("/")
        if issuer_path:
            as_candidates = [
                f"{issuer_origin}/.well-known/oauth-authorization-server{issuer_path}",
                f"{issuer_origin}/.well-known/openid-configuration{issuer_path}",
                f"{issuer_base}/.well-known/openid-configuration",
            ]
        else:
            as_candidates = [
                f"{issuer_base}/.well-known/oauth-authorization-server",
                f"{issuer_base}/.well-known/openid-configuration",
            ]

        metadata = None
        discovery_url = None
        for candidate in as_candidates:
            body = _get_json(client, candidate)
            if body is not None:
                metadata = body
                discovery_url = candidate
                break

    if metadata is None or discovery_url is None:
        raise McpAuthError(
            f"Could not discover OAuth metadata for MCP server {entry.name}."
        )
    reported_issuer = metadata.get("issuer", issuer)
    if not isinstance(reported_issuer, str) or reported_issuer != issuer:
        raise McpAuthError(
            f"OAuth metadata for MCP server {entry.name} named another issuer."
        )

    issuer_origin_tuple = _origin(issuer_parts)
    issuer_is_loopback = _is_loopback_http(issuer_parts)
    endpoints = {}
    for key in oauth.ENDPOINTS:
        if key in metadata:
            raw = metadata[key]
            _validate_url(
                raw,
                allow_loopback_http=issuer_is_loopback,
                required_origin=issuer_origin_tuple,
            )
            endpoints[key] = raw
    if "authorization_endpoint" not in endpoints or "token_endpoint" not in endpoints:
        raise McpAuthError(
            f"OAuth metadata for MCP server {entry.name} is missing required endpoints."
        )
    registration_endpoint = metadata.get("registration_endpoint")
    if registration_endpoint is not None:
        _validate_url(
            registration_endpoint,
            allow_loopback_http=issuer_is_loopback,
            required_origin=issuer_origin_tuple,
        )
    scopes = tuple(entry.oauth_scopes)
    return DiscoveredOAuth(
        issuer=issuer,
        discovery_url=discovery_url,
        endpoints=endpoints,
        registration_endpoint=registration_endpoint,
        scopes=scopes,
    )


def _saved_client_id(store, pid, expected_url, *, expected_issuer):
    registry = store.registry()
    if not registry:
        return None
    expected_subject = oauth.resource_subject(expected_issuer, expected_url)
    provider_state = registry["providers"].get(pid, {})
    active_ref = provider_state.get("active_ref_id")
    if active_ref and active_ref in registry["entries"]:
        row = registry["entries"][active_ref]
        identity = row.get("portable_identity") or {}
        if (row.get("url") == expected_url
                and identity.get("subject") == expected_subject
                and isinstance(identity.get("client_id"), str) and identity["client_id"]):
            return identity["client_id"]
    for row in registry["entries"].values():
        identity = row.get("portable_identity") or {}
        if (identity.get("provider") == pid
                and row.get("url") == expected_url
                and identity.get("subject") == expected_subject
                and isinstance(identity.get("client_id"), str) and identity["client_id"]):
            return identity["client_id"]
    return None


def _active_oauth_row(store, pid):
    registry = store.registry()
    if not registry:
        return None
    active_ref = registry["providers"].get(pid, {}).get("active_ref_id")
    if not active_ref:
        return None
    return registry["entries"].get(active_ref)


def register_dynamic_client(entry, discovered, *, transport=None, device_name=None):
    """Perform RFC 7591 Dynamic Client Registration for a public PKCE client."""
    if not discovered.registration_endpoint:
        raise McpAuthError(
            f"MCP server {entry.name} requires oauth_client_id because its OAuth server "
            "does not advertise dynamic client registration."
        )
    payload = {
        "client_name": paths.agent_name_hint(device=device_name),
        "redirect_uris": [f"http://{oauth.CALLBACK_HOST}{oauth.CALLBACK_PATH}"],
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": "none",
    }
    try:
        with httpx2.Client(
            timeout=oauth.HTTP_SECONDS,
            follow_redirects=False,
            trust_env=transport is None,
            transport=transport,
        ) as client:
            response = client.post(discovered.registration_endpoint, json=payload)
    except httpx2.RequestError:
        raise McpAuthError(
            f"Could not reach OAuth registration for MCP server {entry.name}."
        ) from None
    if response.status_code not in (200, 201):
        raise McpAuthError(
            f"OAuth client registration failed for MCP server {entry.name} "
            f"(HTTP {response.status_code})."
        )
    try:
        body = response.json()
    except (ValueError, RecursionError):
        body = None
    client_id = body.get("client_id") if isinstance(body, dict) else None
    if not isinstance(client_id, str) or not CLIENT_ID_PATTERN.fullmatch(client_id):
        raise McpAuthError(
            f"OAuth client registration for MCP server {entry.name} returned no valid client_id."
        )
    return client_id


def _build_kernel(store, entry, issuer, discovery_url, endpoints, client_id, *, transport=None):
    provider = AuthProvider(
        provider_id=provider_id(entry.name, entry.url),
        title=entry.name,
        flow="pkce_loopback",
        issuer=issuer,
        resource=entry.url,
        discovery_url=discovery_url,
        scopes=tuple(entry.oauth_scopes),
        default_endpoints=endpoints,
        client_registration="static",
        client_id=client_id,
        identity_mode="resource",
        target_noun="MCP server",
    )
    return AuthKernel(
        provider, store=store, owner="mcp", target=entry.name, transport=transport,
    )


def _default_oauth_discovery_url(issuer):
    parts = _validate_url(issuer, allow_loopback_http=True)
    origin = f"{parts.scheme}://{parts.netloc}"
    path = parts.path.rstrip("/")
    if path:
        return f"{origin}/.well-known/oauth-authorization-server{path}"
    return f"{origin}/.well-known/oauth-authorization-server"


def _matching_resource_rows(registry, pid, url):
    if not registry:
        return {}
    matched = {}
    for ref, row in registry["entries"].items():
        identity = row.get("portable_identity") or {}
        if identity.get("provider") != pid or row.get("url") != url:
            continue
        parsed = oauth.parse_resource_subject(identity.get("subject"))
        if parsed is None or parsed[1] != url:
            continue
        matched[ref] = (row, parsed[0])
    return matched


def build_pinned_oauth_kernel(
    custody_dir, entry, saved_issuer, saved_client_id, *, transport=None,
):
    """Build an AuthKernel pinned strictly to one saved grant's issuer."""
    if entry.auth != "oauth" or not entry.url:
        raise McpAuthError(f"MCP server {entry.name} is not configured for OAuth.")
    store = CustodyStore(custody_dir)
    return _build_kernel(
        store, entry, saved_issuer, _default_oauth_discovery_url(saved_issuer),
        {}, saved_client_id or entry.oauth_client_id or "unregistered",
        transport=transport,
    )


def _pending_drained_grants(registry, pid, entry, owned_generations, *, exclude_reg_id=None):
    matched = _matching_resource_rows(registry, pid, entry.url)
    found = []
    for row, saved_issuer in matched.values():
        state = row.get("auth_state") or {}
        gen = state.get("signing_out_generation")
        identity = row["portable_identity"]
        reg_id = identity["registration_id"]
        if oauth.abandoned_grants(registry, row, exclude_reg_id):
            # The exchange resolved to an active bystander. Its own issuer
            # must receive only the abandoned token, without fencing the account.
            found.append((reg_id, saved_issuer, identity["client_id"], None))
        elif (reg_id != exclude_reg_id
                and row.get("slot_id") is None
                and disconnect_pending(row)
                and gen in owned_generations):
            client_id = (
                entry.oauth_client_id or identity.get("client_id") or "unregistered"
            )
            found.append((reg_id, saved_issuer, client_id, gen))
    return found


def logout_oauth_resource(
    custody_dir, entry, *, registration_id=None, force_local=False, on_fenced=None,
):
    """Atomically fence, drain exact owned generations, and disconnect one MCP OAuth account."""
    if entry.auth != "oauth" or not entry.url:
        raise McpAuthError(f"MCP server {entry.name} is not configured for OAuth.")
    store = CustodyStore(custody_dir)
    pid = provider_id(entry.name, entry.url)
    target_info, generation, owned_generations = oauth.fence_resource_disconnect(
        store, pid, entry.url, registration_id=registration_id,
    )
    owner = target_info[0] if target_info else None
    oauth.cancel_fenced_logins(store, on_fenced, oauth.LogoutFence(owner, generation))
    if generation is None:
        return "local_only_forced" if force_local else "revoked"
    target_reg_id = None
    target_kernel = None
    if target_info is not None:
        target_reg_id, saved_issuer, saved_client_id = target_info
        target_kernel = build_pinned_oauth_kernel(
            custody_dir, entry, saved_issuer, saved_client_id,
        )
        target_kernel.stage_fenced_disconnect(
            target_reg_id, generation, force_local=force_local,
        )
    with store.changing_registration(oauth.unbound_lock_id_for(pid)):
        drained = _pending_drained_grants(
            store.registry(), pid, entry, owned_generations,
            exclude_reg_id=target_reg_id,
        )
    any_drained_pending = False
    for drain_reg_id, drain_issuer, drain_client_id, drain_gen in drained:
        drain_kernel = build_pinned_oauth_kernel(
            custody_dir, entry, drain_issuer, drain_client_id,
        )
        if drain_gen is None:
            if not drain_kernel.drain_abandoned_grants(drain_reg_id, target_reg_id, force_local=force_local):
                any_drained_pending = True
            continue
        drain_rev = drain_kernel.revoke_fenced_registration(
            drain_reg_id, drain_gen, force_local=force_local, keep_fence=True,
        )
        if drain_rev == "pending_remote_confirmation":
            any_drained_pending = True
    target_rev = "local_only_forced" if force_local else "revoked"
    if target_kernel is not None:
        target_rev = target_kernel.revoke_fenced_registration(
            target_reg_id, generation,
            force_local=force_local, keep_fence=True,
        )
    if not any_drained_pending:
        oauth.clear_stale_resource_fences(store, pid, entry.url, owned_generations)
    if target_rev == "pending_remote_confirmation" or any_drained_pending:
        return "pending_remote_confirmation"
    return "local_only_forced" if force_local else target_rev


def oauth_resource_summary(custody_dir, entry):
    """Offline summary of all OAuth accounts bound to `(entry.name, entry.url)`."""
    store = CustodyStore(custody_dir)
    registry = store.registry()
    pid = provider_id(entry.name, entry.url)
    matched = _matching_resource_rows(registry, pid, entry.url)
    if not matched:
        return {"account": None, "accounts": []}
    active_ref = (registry.get("providers") or {}).get(pid, {}).get("active_ref_id")
    active = matched[active_ref][0] if active_ref in matched else None
    backend = registry["storage_backend"]
    accounts = []
    for row, saved_issuer in matched.values():
        identity = row["portable_identity"]
        client_id = entry.oauth_client_id or identity.get("client_id") or "unregistered"
        kernel = build_pinned_oauth_kernel(custody_dir, entry, saved_issuer, client_id)
        accounts.append(kernel._summary(row, active, backend))
    return {
        "account": next((item for item in accounts if item["active"]), None),
        "accounts": accounts,
    }


def oauth_kernel(
    custody_dir, entry, *, allow_dcr=False, allow_fallback=False,
    transport=None, device_name=None, resource_metadata_url=None,
):
    """Build an AuthKernel for one OAuth MCP server backed by CustodyStore."""
    if entry.auth != "oauth" or not entry.url:
        raise McpAuthError(f"MCP server {entry.name} is not configured for OAuth.")
    store = CustodyStore(custody_dir)
    pid = provider_id(entry.name, entry.url)
    try:
        discovered = discover_oauth(
            entry, transport=transport, resource_metadata_url=resource_metadata_url,
        )
    except McpAuthError:
        if not allow_fallback:
            raise
        parsed = _validate_url(entry.url, allow_loopback_http=True, allow_query=True)
        fallback_issuer = f"{parsed.scheme}://{parsed.netloc}"
        discovered = DiscoveredOAuth(
            issuer=fallback_issuer,
            discovery_url=f"{fallback_issuer}/.well-known/oauth-authorization-server",
            endpoints={},
            scopes=tuple(entry.oauth_scopes),
        )
    client_id = entry.oauth_client_id or _saved_client_id(
        store, pid, entry.url, expected_issuer=discovered.issuer,
    )
    if not client_id:
        if allow_dcr:
            client_id = register_dynamic_client(
                entry, discovered, transport=transport, device_name=device_name,
            )
        elif allow_fallback:
            client_id = "unregistered"
        else:
            raise McpAuthError(
                f"Sign in with {entry.name} to use this MCP server "
                f"(zero mcp login {entry.name})."
            )
    return _build_kernel(
        store, entry, discovered.issuer, discovered.discovery_url,
        discovered.endpoints, client_id, transport=transport,
    )


class McpOAuthAuth(httpx2.Auth):
    """Origin-pinned OAuth bearer injector with single-flight 401 refresh retry."""

    def __init__(self, server_name, expected_url, kernel, *, registration_id=None):
        self.server_name = server_name
        try:
            parsed = urlsplit(expected_url)
        except ValueError:
            raise McpAuthError(f"MCP server {server_name} has an invalid URL.") from None
        self.expected_origin = _origin(parsed)
        self.kernel = kernel
        self.registration_id = registration_id

    def _check_origin(self, request):
        try:
            parsed = urlsplit(str(request.url))
        except ValueError:
            raise McpAuthError(f"MCP server {self.server_name} has an invalid URL.") from None
        if _origin(parsed) != self.expected_origin:
            raise McpAuthError(
                f"Refused to send MCP OAuth credentials for {self.server_name} "
                "to a different origin."
            )

    def _sign_in_hint(self, error):
        return McpAuthError(f"{error} (zero mcp login {self.server_name})")

    def _get_token(self, *, rejected_token=None):
        try:
            _, token = self.kernel.access(
                registration_id=self.registration_id,
                rejected_token=rejected_token,
            )
            return token
        except (SignInError, CustodyError) as error:
            raise self._sign_in_hint(error) from None

    async def async_auth_flow(self, request):
        self._check_origin(request)
        token = await asyncio.to_thread(self._get_token)
        request.headers["Authorization"] = f"Bearer {token}"
        response = yield request
        if response.status_code == 401:
            await response.aread()
            refreshed = await asyncio.to_thread(self._get_token, rejected_token=token)
            request.headers["Authorization"] = f"Bearer {refreshed}"
            retry = yield request
            if retry.status_code == 401:
                await retry.aread()
                raise McpAuthError(
                    f"Sign in with {self.server_name} to use this MCP server "
                    f"(zero mcp login {self.server_name})."
                )

    def sync_auth_flow(self, request):
        self._check_origin(request)
        token = self._get_token()
        request.headers["Authorization"] = f"Bearer {token}"
        response = yield request
        if response.status_code == 401:
            response.read()
            refreshed = self._get_token(rejected_token=token)
            request.headers["Authorization"] = f"Bearer {refreshed}"
            retry = yield request
            if retry.status_code == 401:
                retry.read()
                raise McpAuthError(
                    f"Sign in with {self.server_name} to use this MCP server "
                    f"(zero mcp login {self.server_name})."
                )


def build_http_auth(custody_dir, entry, *, transport=None):
    """Build an origin-pinned McpOAuthAuth for a signed-in OAuth MCP server."""
    if entry.auth != "oauth":
        return None
    store = CustodyStore(custody_dir)
    pid = provider_id(entry.name, entry.url)
    row = _active_oauth_row(store, pid)
    if not is_oauth_ready(row, expected_url=entry.url):
        raise McpAuthError(
            f"Sign in with {entry.name} to use this MCP server "
            f"(zero mcp login {entry.name})."
        )
    discovered = discover_oauth(entry, transport=transport)
    if not is_oauth_ready(row, expected_url=entry.url, expected_issuer=discovered.issuer):
        raise McpAuthError(
            f"The OAuth issuer for MCP server {entry.name} changed. Sign in again "
            f"(zero mcp login {entry.name})."
        )
    client_id = entry.oauth_client_id or _saved_client_id(
        store, pid, entry.url, expected_issuer=discovered.issuer,
    )
    if not client_id:
        raise McpAuthError(
            f"Sign in with {entry.name} to use this MCP server "
            f"(zero mcp login {entry.name})."
        )
    registration_id = row["portable_identity"]["registration_id"]
    kernel = _build_kernel(
        store, entry, discovered.issuer, discovered.discovery_url,
        discovered.endpoints, client_id, transport=transport,
    )
    return McpOAuthAuth(entry.name, entry.url, kernel, registration_id=registration_id)


def entry_credentials_ready(custody_dir, entry):
    """Metadata-only check whether all ${VAR} secrets and/or OAuth grants are saved."""
    store = CustodyStore(custody_dir)
    needed = listed.referenced_vars(entry)
    if needed:
        if entry.url and listed.header_referenced_vars(entry):
            try:
                check_secret_transport_url(entry)
            except McpAuthError:
                return False
        row = store.entries().get(credential_ref(entry.name))
        if (row is None
                or row.get("slot_id") is None
                or row.get("owner") != "mcp"
                or row.get("target") != entry.name
                or row.get("kind") != "service_secret"
                or row.get("url") != recipient_url(entry)
                or not needed.issubset(row.get("parts") or ())):
            return False
    if entry.auth == "oauth":
        row = _active_oauth_row(store, provider_id(entry.name, entry.url))
        if not is_oauth_ready(row, expected_url=entry.url):
            return False
    return True
