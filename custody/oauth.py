"""Provider-independent OAuth flows and their durable grant lifecycle."""

import base64
import binascii
import hashlib
import hmac
import json
import re
import secrets
import socket
import threading
import time
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit
from uuid import uuid4

import httpx2
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

import paths
from .store import (
    CustodyError, CustodyStore, disconnect_pending, provider_state, registration_id,
    queue_revocation, registration_ref, revocations_for, signed_in, version_entry, without_revocations,
)

CALLBACK_HOST = "127.0.0.1"
CALLBACK_PATH = "/auth/callback"
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})
DEFAULT_TARGET_NOUN = "model server"
LOGIN_SECONDS = 600
HTTP_SECONDS = 8
CLOCK_SKEW_SECONDS = 60
REFRESH_SKEW_SECONDS = 60
DEVICE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"
ENDPOINTS = ("authorization_endpoint", "token_endpoint", "jwks_uri",
             "device_authorization_endpoint", "userinfo_endpoint")
CLIENT_REJECTED = ("invalid_client", "unauthorized_client")
PENDING_DISCONNECT = "Finish disconnecting this account before signing in again."
STORAGE_ERROR = "Could not read or save the local sign-in."


class SignInError(Exception):
    """A sign-in error safe to report without OAuth values or HTTP bodies."""


class SignInUnavailable(SignInError):
    """A temporary failure reaching the sign-in service."""


class ReauthorizationRequired(SignInError):
    """The token endpoint permanently rejected the grant."""


class IdentityError(SignInError):
    """The provider did not supply a verified account identity."""


@dataclass(frozen=True)
class AuthProvider:
    provider_id: str
    title: str
    flow: str
    issuer: str
    resource: str
    discovery_url: str
    scopes: tuple[str, ...]
    inference_scopes: frozenset[str] = frozenset()
    default_endpoints: dict[str, str] = field(default_factory=dict)
    client_registration: str = "static"
    client_id: str | None = None
    initial_client_id: str | None = None
    client_id_pattern: re.Pattern[str] | None = None
    identity_mode: str = "oidc_jwks"
    extra_request_headers: dict[str, str] = field(default_factory=dict)
    workspace_claim_extractor: Callable[[dict], str | None] | None = None
    inference_scope_check: Callable[[list[str]], bool] | None = None
    inference_permission: str = "access"
    target_noun: str = DEFAULT_TARGET_NOUN

    def __post_init__(self):
        registration_ref(self.provider_id, "0" * 64)
        if (self.flow not in ("pkce_loopback", "device_code")
                or self.identity_mode not in ("oidc_jwks", "userinfo", "resource")):
            raise ValueError("Invalid OAuth flow or identity mode.")
        if self.client_registration == "static":
            if not self.is_client_id(self.client_id):
                raise ValueError("A public OAuth client needs a valid client ID.")
        elif (self.client_registration != "dynamic" or self.flow != "pkce_loopback"
              or not self.initial_client_id or self.client_id_pattern is None):
            raise ValueError("Dynamic OAuth registration needs PKCE and a client ID pattern.")
        if self.default_endpoints.keys() - set(ENDPOINTS):
            raise ValueError("Default sign-in endpoints cannot include revocation.")

    @property
    def _use_target(self):
        return "these models" if self.target_noun == DEFAULT_TARGET_NOUN else f"this {self.target_noun}"

    @property
    def signed_out(self):
        return f"Sign in with {self.title} to use this {self.target_noun}."

    @property
    def sign_in_again(self):
        return f"The {self.title} session ended. Sign in again to use {self._use_target}."

    @property
    def account_changed(self):
        return f"The active {self.title} account changed. Try again."

    @property
    def unreachable(self):
        return f"{self.title} sign-in could not reach its service. Try again."

    def is_client_id(self, value):
        return (isinstance(value, str) and re.fullmatch(r"[!-~]{1,512}", value) is not None
                and (self.client_id_pattern is None or self.client_id_pattern.fullmatch(value) is not None))

    def allows_inference(self, scopes):
        return (self.inference_scopes.issubset(scopes)
                and (self.inference_scope_check is None or self.inference_scope_check(scopes)))

    def not_ready_reason(self, row):
        if row is None or not signed_in(row):
            return self.signed_out
        if self.identity_mode == "resource":
            identity = row.get("portable_identity") or {}
            if (row.get("url") != self.resource
                    or identity.get("subject") != resource_subject(self.issuer, self.resource)):
                return self.signed_out
        state = row["auth_state"]
        if state["reauthorize"]:
            return self.sign_in_again
        if not self.allows_inference(state["scopes"]):
            return f"Sign in again and approve {self.inference_permission} to use {self._use_target}."
        if not state["has_refresh"] and not _current(row):
            return self.sign_in_again
        return None

    def workspace(self, claims):
        return self.workspace_claim_extractor(claims) if self.workspace_claim_extractor else None

    def bound_client_rejected(self):
        return SignInError(
            f"{self.title} refused this saved Connected App. Sign in with --new-account to register a new one."
        )


def resource_subject(issuer, resource):
    """Canonical portable subject binding an OAuth grant to issuer and resource."""
    return "resource:" + json.dumps([issuer, resource], separators=(",", ":"))


def parse_resource_subject(subject):
    """Parse `(issuer, resource)` from a `resource_subject()` string, or None."""
    if not isinstance(subject, str) or not subject.startswith("resource:"):
        return None
    raw = subject.removeprefix("resource:")
    try:
        parsed = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    if (isinstance(parsed, list) and len(parsed) == 2
            and isinstance(parsed[0], str) and isinstance(parsed[1], str)):
        return parsed[0], parsed[1]
    return None


def _is_loopback_http(parts):
    return parts.scheme == "http" and (parts.hostname or "").lower() in LOOPBACK_HOSTS


def _base64url(value):
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def _decode(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", value):
        raise ValueError("invalid base64url")
    return base64.b64decode(value + "=" * (-len(value) % 4), b"-_", validate=True)


def _text(row, name):
    value = row.get(name)
    return value if isinstance(value, str) and value.strip() else None


def _current(row):
    state = row["auth_state"]
    return time.time() < state["refresh_at" if state["has_refresh"] else "expires_at"]


def _token_set(grant, previous, received_at):
    expires_in = grant.get("expires_in")
    access = _text(grant, "access_token")
    if (not access or not re.fullmatch(r"[!-~]+", access)
            or type(expires_in) is not int or not 0 < expires_in <= 365 * 86400
            or str(grant.get("token_type", "Bearer")).casefold() != "bearer"):
        raise SignInError("The sign-in service did not return a usable access token.")
    refresh = _text(grant, "refresh_token") or previous.get("refresh_token")
    identity = _text(grant, "id_token") or previous.get("id_token")
    tokens = {"access_token": access, "refresh_token": refresh, "id_token": identity}
    expires_at = received_at + expires_in
    return {part: value for part, value in tokens.items() if value is not None}, {
        "expires_at": expires_at,
        "refresh_at": expires_at - min(REFRESH_SKEW_SECONDS, expires_in / 2),
        "has_refresh": refresh is not None,
    }


def unbound_lock_id_for(provider_id):
    """Shared registration lock identifier for unknown-identity sign-in exchanges."""
    return registration_id("__unbound__", provider_id, None)


@dataclass(frozen=True)
class LogoutFence:
    owner: str | None
    generation: int | None


def cancel_fenced_logins(store, on_fenced, fence):
    """Let every canceled bound exchange account for its grant before scanning the queue."""
    if on_fenced is None:
        return
    for identifier in on_fenced(fence) or ():
        with store.changing_registration(identifier):
            pass


def abandoned_grants(registry, row, owner):
    """Select canceled grants without disconnecting the surviving account."""
    identifier = row["portable_identity"]["registration_id"]
    if row["slot_id"] is None or identifier == owner:
        return []
    # With no active or pending target, an unbound exchange owns its
    # abandoned grant under the registration it ultimately resolved to.
    if owner is None:
        owner = identifier
    bindings = registry["revocable_tokens"]
    return [item for item in revocations_for(registry, row)
            if bindings[item["revocation_id"]]["signing_out_owner"] == owner]


def owns_abandoned_grant(registry, row):
    # A peer may have finished signing out this account while the canceled
    # exchange was still at the provider. Its queue survives that fence.
    if row["slot_id"] is not None:
        return False
    identity = row["portable_identity"]
    return any(
        abandoned_grants(registry, other, identity["registration_id"])
        for other in registry["entries"].values()
        if other["kind"] == "oauth" and other["portable_identity"]["provider"] == identity["provider"]
    )


def _initiator(registry, row):
    if row["slot_id"] is not None:
        return row["portable_identity"]["registration_id"]
    for item in revocations_for(registry, row):
        return registry["revocable_tokens"][item["revocation_id"]]["signing_out_owner"]
    return row["portable_identity"]["registration_id"]


def _generation_owner(registry, row, generation):
    identity = row["portable_identity"]
    if generation is not None:
        for other in registry["entries"].values():
            if (other["kind"] == "oauth" and other["portable_identity"]["provider"] == identity["provider"]
                    and other["auth_state"]["signing_out_generation"] == generation):
                return _initiator(registry, other)
    return identity["registration_id"]


def fence_resource_disconnect(store, provider_id, resource_url, *, registration_id=None):
    """Atomically select at most one resource account and advance logout_generation."""
    with store.changing(metadata_only=True) as change:
        registry = change.registry
        if registry is None:
            return None, None, frozenset()
        provider = registry["providers"].get(provider_id) or provider_state()
        resource_accounts = {}
        for ref, row in registry["entries"].items():
            if row.get("kind") != "oauth":
                continue
            identity = row.get("portable_identity") or {}
            if identity.get("provider") != provider_id or row.get("url") != resource_url:
                continue
            parsed = parse_resource_subject(identity.get("subject"))
            if parsed is None or parsed[1] != resource_url:
                continue
            resource_accounts[ref] = (row, parsed[0])
        if registration_id is not None:
            try:
                target_ref = registration_ref(provider_id, registration_id)
            except CustodyError:
                raise SignInError("Choose a saved sign-in account.") from None
            if target_ref not in resource_accounts:
                raise SignInError("Choose a saved sign-in account.")
        else:
            active_ref = provider.get("active_ref_id")
            if active_ref in resource_accounts:
                target_ref = active_ref
            else:
                token_pending = [
                    ref for ref, (row, _) in resource_accounts.items()
                    if (row["auth_state"]["disconnect_pending"]
                        or (row["slot_id"] is not None
                            and row["auth_state"]["signing_out_generation"] is not None))
                ]
                if len(token_pending) > 1:
                    raise SignInError("Choose the account whose disconnect you want to retry.")
                if len(token_pending) == 1:
                    target_ref = token_pending[0]
                else:
                    stale_fenced = [
                        ref for ref, (row, _) in resource_accounts.items()
                        if row["auth_state"]["signing_out_generation"] is not None
                        or owns_abandoned_grant(registry, row)
                    ]
                    if len(stale_fenced) > 1:
                        raise SignInError("Choose the account whose disconnect you want to retry.")
                    if len(stale_fenced) == 1:
                        target_ref = stale_fenced[0]
                    elif len(resource_accounts) == 1:
                        target_ref = next(iter(resource_accounts))
                    else:
                        target_ref = None
        generation = provider["logout_generation"] + 1
        owned = {generation}
        updated_entries = dict(registry["entries"])
        changed_entries = False
        target_info = None
        if target_ref is not None:
            row, saved_issuer = resource_accounts[target_ref]
            prior_gen = row["auth_state"]["signing_out_generation"]
            # An explicit retry of a bystander cannot inherit its initiator's other grants.
            if _initiator(registry, row) != row["portable_identity"]["registration_id"]:
                prior_gen = None
            if prior_gen is not None:
                owned.add(prior_gen)
            state = {**row["auth_state"], "signing_out_generation": generation}
            updated_entries[target_ref] = version_entry({**row, "auth_state": state}, row)
            changed_entries = True
            if prior_gen is not None:
                # Re-tag all matching resource rows from prior_gen to preserve ownership across repeated crashes.
                for ref, (other_row, _) in resource_accounts.items():
                    if ref == target_ref:
                        continue
                    other_state = other_row["auth_state"]
                    if other_state["signing_out_generation"] == prior_gen:
                        updated_entries[ref] = version_entry(
                            {**other_row, "auth_state": {**other_state, "signing_out_generation": generation}},
                            other_row,
                        )
            identity = row["portable_identity"]
            target_info = (identity["registration_id"], saved_issuer, identity["client_id"])
        new_registry = {
            **registry,
            "providers": {
                **registry["providers"],
                provider_id: {**provider, "logout_generation": generation},
            },
        }
        if changed_entries:
            new_registry["entries"] = updated_entries
        change.commit(new_registry, None)
        return target_info, generation, frozenset(owned)


def clear_stale_resource_fences(store, provider_id, resource_url, generations):
    """Clear signing_out_generation bookmarks on terminal rows once no pending drains remain."""
    if not generations:
        return
    with store.changing(metadata_only=True) as change:
        registry = change.registry
        if registry is None:
            return
        matched = []
        for ref, row in registry["entries"].items():
            if row.get("kind") != "oauth":
                continue
            identity = row.get("portable_identity") or {}
            if identity.get("provider") != provider_id or row.get("url") != resource_url:
                continue
            parsed = parse_resource_subject(identity.get("subject"))
            if parsed is None or parsed[1] != resource_url:
                continue
            matched.append((ref, row))
        still_pending_gens = {
            row["auth_state"]["signing_out_generation"]
            for _, row in matched
            if row["auth_state"]["disconnect_pending"]
            and row["auth_state"]["signing_out_generation"] in generations
        }
        if still_pending_gens:
            return
        updated_entries = dict(registry["entries"])
        changed = False
        for ref, row in matched:
            state = row["auth_state"]
            if (row["slot_id"] is None
                    and not state["disconnect_pending"]
                    and state["signing_out_generation"] in generations):
                updated_entries[ref] = version_entry(
                    {**row, "auth_state": {**state, "signing_out_generation": None}},
                    row,
                )
                changed = True
        if changed:
            change.commit({**registry, "entries": updated_entries}, None)


class AuthKernel:
    """OAuth operations in one provider's shared custody store."""

    def __init__(self, provider, store=None, *, owner="auth", target=None, transport=None):
        self.provider = provider
        self.store = CustodyStore() if store is None else store
        self.owner = owner
        self.target = target or provider.provider_id
        self.transport = transport
        self._discovery = None
        self._jwks = {}
        self._unbound_lock_id = unbound_lock_id_for(self.provider.provider_id)

    def _ref(self, identifier):
        try:
            return registration_ref(self.provider.provider_id, identifier)
        except CustodyError:
            raise SignInError("Choose a saved sign-in account.") from None

    def _provider_state(self, registry):
        return registry["providers"].get(self.provider.provider_id, {}) if registry else {}

    def _matches_resource(self, row):
        if row is None:
            return False
        if self.provider.identity_mode != "resource":
            return True
        identity = row.get("portable_identity") or {}
        return (
            row.get("url") == self.provider.resource
            and identity.get("subject") == resource_subject(self.provider.issuer, self.provider.resource)
        )

    def _accounts(self, registry):
        return {
            ref: row for ref, row in (registry["entries"].items() if registry else ())
            if row.get("portable_identity", {}).get("provider") == self.provider.provider_id
            and self._matches_resource(row)
        }

    def _active(self, registry):
        ref = self._provider_state(registry).get("active_ref_id")
        row = registry["entries"].get(ref) if registry and ref is not None else None
        return row if self._matches_resource(row) else None

    def _not_ready(self, row):
        return self.provider.not_ready_reason(row)

    def _summary(self, row, active, backend):
        state, identity = row["auth_state"], row["portable_identity"]
        pending = disconnect_pending(row)
        return {
            "registration_id": identity["registration_id"],
            "account_label": state["account_label"],
            "active": row is active,
            "signed_in": signed_in(row),
            "scopes_ok": self.provider.allows_inference(state["scopes"]) and not state["reauthorize"],
            "inference_ready": self._not_ready(row) is None,
            "disconnect_pending": pending,
            "revocation_status": "pending" if pending else state["revocation_status"],
            "revocation_error": state["revocation_error"],
            "agent_name_hint": identity["agent_name_hint"],
            "client_id_prefix": identity["client_id"][:12],
            "storage_backend": backend,
        }

    def summary(self):
        return self._accounts_summary(self.store.registry())

    def _accounts_summary(self, registry):
        active = self._active(registry)
        accounts = [self._summary(row, active, registry["storage_backend"])
                    for row in self._accounts(registry).values()]
        return {"account": next((row for row in accounts if row["active"]), None), "accounts": accounts}

    def use_account(self, registration_id):
        ref = self._ref(registration_id)
        with self.store.changing(metadata_only=True) as change:
            row = change.get_entry(ref)
            if row is None or not signed_in(row) or not self._matches_resource(row):
                raise SignInError("Choose a signed-in account.")
            provider = self._provider_state(change.registry)
            if provider["active_ref_id"] != ref:
                self._commit(change, provider={**provider, "active_ref_id": ref})
            return self._accounts_summary(change.registry)

    def active_id(self):
        row = self._active(self.store.registry())
        return row["portable_identity"]["registration_id"] if row else None

    def not_ready_reason(self):
        return self._not_ready(self._active(self.store.registry()))

    def _grant(self, expected_id):
        registry = self.store.registry()
        row = self._active(registry)
        if reason := self._not_ready(row):
            raise SignInError(reason)
        if expected_id not in (None, row["portable_identity"]["registration_id"]):
            raise SignInError(self.provider.account_changed)
        ref = row["ref_id"]
        registry, slots = self.store._snapshot(secrets=True, ref_id=ref)
        row = self._active(registry)
        if reason := self._not_ready(row):
            raise SignInError(reason)
        identifier = row["portable_identity"]["registration_id"]
        if row["ref_id"] != ref or expected_id not in (None, identifier):
            raise SignInError(self.provider.account_changed)
        return identifier, row, slots[row["slot_id"]]

    def require_ready(self, registration_id=None):
        """Admit the current local grant without talking to the provider."""
        identifier, _, _ = self._grant(registration_id)
        return identifier

    def http(self, *, timeout_seconds=HTTP_SECONDS, **options):
        return httpx2.Client(timeout=timeout_seconds, follow_redirects=False,
                             trust_env=self.transport is None, transport=self.transport, **options)

    def _request(self, url, *, data=None, headers=None):
        try:
            with self.http() as client:
                if data is None:
                    return client.get(url, headers=headers)
                return client.post(url, data=data, headers=headers)
        except httpx2.RequestError:
            raise SignInUnavailable(self.provider.unreachable) from None

    @staticmethod
    def _body(response):
        try:
            body = response.json()
        except (ValueError, RecursionError):
            return None
        return body if isinstance(body, dict) else None

    def _json(self, url, *, data=None, headers=None, bound=False):
        response = self._request(url, data=data, headers=headers)
        status, body = response.status_code, self._body(response)
        if status in (408, 429) or status >= 500:
            raise SignInUnavailable(self.provider.unreachable)
        if 400 <= status < 500:
            detail = f"{self.provider.title} refused the sign-in request (HTTP {status})."
            if data is not None:
                if status == 400:
                    error = (body or {}).get("error")
                    if bound and error in CLIENT_REJECTED:
                        raise self.provider.bound_client_rejected()
                    if error == "invalid_grant":
                        detail = self.provider.sign_in_again
                raise ReauthorizationRequired(detail)
            raise SignInError(detail)
        if 200 <= status < 300 and body is not None:
            return body
        raise SignInError(f"{self.provider.title} returned an invalid sign-in response.")

    def _endpoint(self, url):
        if isinstance(url, str):
            try:
                target = urlsplit(url)
                issuer = urlsplit(self.provider.issuer)
                _ = target.port
                _ = issuer.port
                scheme_ok = (
                    (target.scheme == issuer.scheme == "https")
                    or (_is_loopback_http(issuer) and _is_loopback_http(target))
                )
                if (scheme_ok and target.netloc == issuer.netloc
                        and target.username is None and target.password is None
                        and re.fullmatch(r"/[A-Za-z0-9_./-]+", target.path)
                        and url == f"{target.scheme}://{target.netloc}{target.path}"
                        and all(part not in (".", "..") for part in target.path.split("/"))):
                    return url
            except ValueError:
                pass
        raise SignInError(f"{self.provider.title}'s sign-in discovery included an untrusted endpoint.")

    def discovery(self, *, allow_defaults=True, refresh=False):
        if self._discovery is not None and not refresh:
            return self._discovery
        defaults = {name: self._endpoint(url) for name, url in self.provider.default_endpoints.items()}
        try:
            found = self._json(self._endpoint(self.provider.discovery_url))
        except SignInError:
            # Pinned endpoints may be usable during a discovery outage.
            if not allow_defaults:
                raise
            return defaults
        if found.get("issuer", self.provider.issuer) != self.provider.issuer:
            raise SignInError(f"{self.provider.title}'s sign-in discovery named another issuer.")
        endpoints = {**defaults, **{name: self._endpoint(found[name])
                                    for name in (*ENDPOINTS, "revocation_endpoint") if name in found}}
        self._discovery = endpoints
        return endpoints

    def _required_endpoint(self, name):
        if url := self.discovery().get(name):
            return url
        raise SignInUnavailable(self.provider.unreachable)

    def verify_identity(self, token, client_id, *, nonce=None):
        try:
            encoded_header, encoded_claims, signature = token.split(".")
            header = json.loads(_decode(encoded_header))
            if header.get("alg") != "RS256" or not (kid := _text(header, "kid")):
                raise IdentityError()
            url = self._required_endpoint("jwks_uri")
            keys = self._jwks.get(url)
            if keys is None:
                keys = self._jwks[url] = self._json(url).get("keys", ())
            key = next((key for key in keys if isinstance(key, dict) and key.get("kid") == kid), None)
            if key is None:
                keys = self._jwks[url] = self._json(url).get("keys", ())
                key = next((key for key in keys if isinstance(key, dict) and key.get("kid") == kid), {})
            if (key.get("kty") != "RSA" or key.get("alg", "RS256") != "RS256"
                    or key.get("use", "sig") != "sig"):
                raise IdentityError()
            public = rsa.RSAPublicNumbers(
                int.from_bytes(_decode(key["e"]), "big"),
                int.from_bytes(_decode(key["n"]), "big"),
            ).public_key()
            public.verify(_decode(signature), f"{encoded_header}.{encoded_claims}".encode("ascii"),
                          padding.PKCS1v15(), hashes.SHA256())
            claims = json.loads(_decode(encoded_claims))
            audience = claims.get("aud")
            audience = [audience] if isinstance(audience, str) else audience
            now = time.time()
            issued, expires = claims.get("iat"), claims.get("exp")
            if (claims.get("iss") != self.provider.issuer or not isinstance(audience, list)
                    or not all(isinstance(value, str) for value in audience)
                    or client_id not in audience
                    or claims.get("azp", client_id if len(audience) == 1 else None) != client_id
                    or not _text(claims, "sub") or type(issued) is not int
                    or type(expires) is not int or expires <= issued
                    or issued > now + CLOCK_SKEW_SECONDS or expires <= now - CLOCK_SKEW_SECONDS
                    or (nonce is not None and claims.get("nonce") != nonce)):
                raise IdentityError()
        except (IdentityError, ValueError, TypeError, KeyError, AttributeError,
                binascii.Error, InvalidSignature, RecursionError):
            raise IdentityError(f"{self.provider.title} returned an ID token that could not be verified.") from None
        return claims

    def _identity(self, tokens, client_id, *, nonce=None):
        if self.provider.identity_mode == "oidc_jwks":
            return self.verify_identity(tokens.get("id_token"), client_id, nonce=nonce)
        if self.provider.identity_mode == "resource":
            return {
                "sub": resource_subject(self.provider.issuer, self.provider.resource),
                "name": self.provider.title,
            }
        try:
            claims = self._json(self._required_endpoint("userinfo_endpoint"),
                                headers={"Authorization": f"Bearer {tokens['access_token']}"})
        except SignInUnavailable:
            raise
        except SignInError:
            raise IdentityError(f"{self.provider.title} refused to verify the account identity.") from None
        if not _text(claims, "sub"):
            raise IdentityError(f"{self.provider.title} returned no verified account identity.")
        return claims

    @staticmethod
    def _check_bound(row):
        if row is not None:
            state = row["auth_state"]
            if state["disconnect_pending"] or state["signing_out_generation"] is not None:
                raise SignInError(PENDING_DISCONNECT)

    @staticmethod
    def _bound_disconnected(row, bound):
        if row is None:
            return False
        if disconnect_pending(row):
            return True
        return (row["revision"] != bound["revision"]
                and row["auth_state"]["revocation_status"] in ("revoked", "local_only_forced"))

    def _resolve_target(self, registry, registration_id, new_account):
        if new_account and registration_id is not None:
            raise SignInError("Choose a saved account or add a new one.")
        provider = self._provider_state(registry)
        accounts = self._accounts(registry)
        ref = self._ref(registration_id) if registration_id is not None else None
        if not new_account and ref is None:
            ref = provider.get("active_ref_id")
            if ref not in accounts:
                ref = None
            if ref is None:
                if len(accounts) == 1:
                    ref = next(iter(accounts))
                elif accounts:
                    raise SignInError("Choose a saved account or use --new-account.")
        row = accounts.get(ref)
        if ref is not None and row is None:
            raise SignInError("Choose a saved sign-in account.")
        return provider, row

    def resolve_login_target(self, registration_id=None, new_account=False):
        _, row = self._resolve_target(self.store.registry(), registration_id, new_account)
        if row is not None:
            return row["portable_identity"]["registration_id"], False
        return None, True

    def start_registration(self, registration_id=None, new_account=False):
        if new_account and registration_id is not None:
            raise SignInError("Choose a saved account or add a new one.")
        with self.store.changing() as change:
            change.prepare()
            provider, row = self._resolve_target(change.registry, registration_id, new_account)
            self._check_bound(row)
            bound = {**row["portable_identity"], "revision": row["revision"]} if row else None
            if bound is not None and not self.provider.is_client_id(bound["client_id"]):
                raise self.provider.bound_client_rejected()
            if not provider:
                provider = provider_state()
                self._commit(change, provider=provider)
            return provider["ext_agent_host_id"], provider["logout_generation"], bound

    def _attempt_is_current(self, attempt):
        with attempt.lock:
            if not attempt.pending():
                return False
        registry = self.store.registry()
        if attempt.bound:
            row = self._accounts(registry).get(self._ref(attempt.bound["registration_id"]))
            if self._bound_disconnected(row, attempt.bound):
                with attempt.lock:
                    attempt.finish("cancelled")
                return False
        elif self._provider_state(registry).get("logout_generation") != attempt.generation:
            with attempt.lock:
                attempt.finish("cancelled")
            return False
        with attempt.lock:
            return attempt.pending()

    def exchange(self, attempt, client_id, code):
        bound = attempt.bound
        lock_id = bound["registration_id"] if bound else self._unbound_lock_id
        with self.store.changing_registration(lock_id):
            if not self._attempt_is_current(attempt):
                return
            received_at = time.time()
            grant = self._json(self._required_endpoint("token_endpoint"), data=self._resource({
                "grant_type": "authorization_code", "client_id": client_id, "code": code,
                "code_verifier": attempt.verifier, "redirect_uri": attempt.redirect_uri,
            }), bound=bound is not None)
            self._accept_grant(attempt, client_id, grant, received_at, registration_locked=bound is not None)

    def _resource(self, data):
        return {**data, "resource": self.provider.resource} if self.provider.resource else data

    def _grant_entry_fields(self, attempt, client_id, grant, claims, identifier, previous):
        label = _text(claims, "email") or _text(claims, "name") or f"{self.provider.title} account"
        label = f"{' '.join(label.split())[:160]} ({identifier[:8]})"
        if self.provider.flow == "device_code" and grant.get("scope") is None:
            scopes = list(self.provider.scopes)
        else:
            scopes = (_text(grant, "scope") or "").split()
        hint = (previous["portable_identity"]["agent_name_hint"] if previous is not None
                else attempt.agent_name_hint)
        identity = {"provider": self.provider.provider_id, "registration_id": identifier,
                    "client_id": client_id, "subject": claims["sub"],
                    "workspace_id": self.provider.workspace(claims),
                    "agent_name_hint": hint}
        host = urlsplit(self.provider.resource).hostname
        entry = {
            "ref_id": self._ref(identifier), "kind": "oauth", "label": label, "owner": self.owner,
            "target": self.target, "url": self.provider.resource, "sites": [host] if host else [],
            "username": _text(claims, "email") or "", "description": f"Sign-in account for {self.target}",
            "portable_identity": identity,
        }
        return label, scopes, entry

    def _accept_grant(self, attempt, client_id, grant, received_at, *, registration_locked=False):
        tokens, expiry = _token_set(grant, {}, received_at)
        claims = self._identity(tokens, client_id, nonce=getattr(attempt, "nonce", None))
        subject, workspace = claims["sub"], self.provider.workspace(claims)
        bound = attempt.bound
        if bound and (subject != bound["subject"] or workspace != bound["workspace_id"]):
            raise SignInError(f"Choose the {self.provider.title} account and workspace saved for this sign-in.")
        identifier = registration_id(client_id, subject, workspace)
        if bound and identifier != bound["registration_id"]:
            raise SignInError("The saved sign-in registration does not match this account.")
        lock = nullcontext() if registration_locked else self.store.changing_registration(identifier)
        with lock:
            with self.store.changing() as change, attempt.lock:
                provider = self._provider_state(change.registry)
                ref = self._ref(identifier)
                previous = change.get_entry(ref)
                if previous is not None and previous["kind"] != "oauth":
                    raise SignInError("This sign-in reference belongs to a different credential.")
                endpoint = (self._discovery or {}).get("revocation_endpoint")
                label, scopes, entry = self._grant_entry_fields(
                    attempt, client_id, grant, claims, identifier, previous,
                )
                state = {
                    "account_label": label, "scopes": scopes,
                    **expiry, "reauthorize": False, "signing_out_generation": None,
                    "disconnect_pending": False, "revocation_status": "active",
                    "revocation_error": None, "revocation_endpoint": endpoint,
                }
                disconnected = bound is not None and self._bound_disconnected(previous, bound)
                stale = disconnected or (bound is None and provider["logout_generation"] != attempt.generation)
                cancelled = not attempt.pending()
                collision = previous is not None and disconnect_pending(previous)
                if stale or cancelled or collision:
                    hint = "refresh_token" if "refresh_token" in tokens else "access_token"
                    fence = attempt.cancelled_by if cancelled else None
                    generation = fence.generation if fence else provider["logout_generation"]
                    if previous is None:
                        previous = version_entry({**entry, "auth_state": state, "slot_id": None, "parts": []}, None)
                    prior = previous["auth_state"]["signing_out_generation"]
                    if not disconnected and (previous["slot_id"] is not None
                                             or previous["auth_state"]["disconnect_pending"]):
                        # Local logout cancels bound attempts too. A bystander's
                        # active grant and any earlier retry remain independent.
                        active = change.slots.get(previous["slot_id"], {})
                        if tokens[hint] not in active.values():
                            slot = uuid4().hex
                            if fence is not None:
                                owner = fence.owner or identifier
                            elif stale:
                                owner = _generation_owner(change.registry, previous, prior or generation)
                            else:
                                owner = _initiator(change.registry, previous)
                            registry = queue_revocation(change.registry, previous, slot, hint, owner)
                            change.commit(registry, {slot: {hint: tokens[hint]}})
                    else:
                        self._disconnect_state(
                            change, previous, "pending", token_type=hint, token=tokens[hint],
                            endpoint=endpoint, signing_out_generation=prior or generation or None,
                            fence=fence,
                        )
                    if not (stale or cancelled):
                        raise SignInError(PENDING_DISCONNECT)
                    attempt.finish("cancelled")
                    return
                slot = uuid4().hex
                row = version_entry({**entry, "parts": list(tokens), "slot_id": slot, "auth_state": state}, previous)
                self._commit(change, provider={**provider, "active_ref_id": ref},
                             row=row, added_slots={slot: tokens})
                attempt.finish("completed")

    def _commit(self, change, *, provider=None, row=None, added_slots=None, registry=None):
        if registry is None:
            registry = change.registry
        if provider is not None:
            registry = {**registry, "providers": {**registry["providers"], self.provider.provider_id: provider}}
        if row is not None:
            registry = {**registry, "entries": {**registry["entries"], row["ref_id"]: row}}
            if added_slots and row["slot_id"] is not None:
                # A provider can return the same grant on login or refresh.
                # Retire superseded retries in the very same registry commit.
                active = added_slots[row["slot_id"]]
                pending = revocations_for(registry, row)
                reused = {key for key, _, token in self._revocation_requests(change, pending)
                          if token in active.values()}
                if reused:
                    registry = without_revocations(registry, reused)
        change.commit(registry, added_slots)

    def access(self, *, registration_id=None, rejected_token=None):
        """Return a bearer for the active grant, refreshing once per registration."""
        identifier, row, tokens = self._grant(registration_id)
        rejected = rejected_token is not None and tokens["access_token"] == rejected_token
        if _current(row) and not rejected:
            return identifier, tokens["access_token"]
        with self.store.changing_registration(identifier):
            _, row, tokens = self._grant(identifier)
            rejected = rejected_token is not None and tokens["access_token"] == rejected_token
            if _current(row) and not rejected:
                return identifier, tokens["access_token"]
            if not row["auth_state"]["has_refresh"]:
                self._replace_grant(row["ref_id"], {"reauthorize": True})
                raise ReauthorizationRequired(self.provider.sign_in_again)
            self._refresh(row, tokens)
            # A disconnect may have fenced this registration during the HTTP request.
            if self._not_ready(self._active(self.store.registry())) is not None:
                raise SignInError(self.provider.account_changed)
            _, _, tokens = self._grant(identifier)
            return identifier, tokens["access_token"]

    def _replace_grant(self, ref, fields, tokens=None):
        with self.store.changing() as change:
            previous = change.get_entry(ref)
            if previous is None or previous["slot_id"] is None:
                raise SignInError(self.provider.account_changed)
            row = {**previous, "auth_state": {**previous["auth_state"], **fields}}
            added_slots = None
            if tokens is not None:
                slot = uuid4().hex
                row = {**row, "slot_id": slot, "parts": list(tokens)}
                added_slots = {slot: tokens}
            self._commit(change, row=version_entry(row, previous), added_slots=added_slots)

    def _refresh(self, row, previous):
        identity, state = row["portable_identity"], row["auth_state"]
        client_id, ref = identity["client_id"], row["ref_id"]
        received_at = time.time()
        try:
            grant = self._json(self._required_endpoint("token_endpoint"), data=self._resource({
                "grant_type": "refresh_token", "client_id": client_id, "refresh_token": previous["refresh_token"],
            }))
        except ReauthorizationRequired:
            self._replace_grant(ref, {"reauthorize": True})
            raise
        if (rotated := _text(grant, "refresh_token")) and rotated != previous["refresh_token"]:
            previous = {**previous, "refresh_token": rotated}
            self._replace_grant(ref, {}, previous)
        scopes = state["scopes"] if "scope" not in grant else (_text(grant, "scope") or "").split()
        tokens, expiry = _token_set(grant, previous, received_at)
        try:
            if not set(state["scopes"]).issubset(scopes):
                raise IdentityError()
            if self.provider.identity_mode == "userinfo" or "id_token" in grant:
                if "id_token" in grant and not _text(grant, "id_token"):
                    raise IdentityError()
                claims = self._identity(tokens, client_id)
                workspace = self.provider.workspace(claims)
                if (claims["sub"] != identity["subject"]
                        or (workspace is not None and workspace != identity["workspace_id"])):
                    raise IdentityError()
        except IdentityError:
            self._replace_grant(ref, {"reauthorize": True})
            raise SignInError(self.provider.sign_in_again) from None
        self._replace_grant(ref, {**expiry, "scopes": scopes}, tokens)

    def _fence_disconnect(self, registration_id):
        with self.store.changing(metadata_only=True) as change:
            registry = change.registry
            provider = self._provider_state(registry)
            accounts = self._accounts(registry)
            if registration_id is None:
                ref = provider.get("active_ref_id")
                if ref not in accounts:
                    ref = None
                if ref is None:
                    pending = [ref for ref, row in accounts.items()
                               if disconnect_pending(row) or owns_abandoned_grant(registry, row)]
                    if len(pending) > 1:
                        raise SignInError("Choose the account whose disconnect you want to retry.")
                    ref = pending[0] if pending else (next(iter(accounts)) if len(accounts) == 1 else None)
            else:
                ref = self._ref(registration_id)
                if ref not in accounts:
                    raise SignInError("Choose a saved sign-in account.")
            if registry is None:
                return None, None
            if not provider:
                provider = provider_state()
            generation = provider["logout_generation"] + 1
            row = accounts.get(ref)
            if row is not None:
                state = {**row["auth_state"], "signing_out_generation": generation}
                row = version_entry({**row, "auth_state": state}, row)
            self._commit(change, provider={**provider, "logout_generation": generation}, row=row)
            if row is None:
                return None, generation
            return row["portable_identity"]["registration_id"], generation

    def _disconnect_state(self, change, row, status, *, token_type=None, token=None, error=None, endpoint=None,
                          signing_out_generation=None, keep_fence=False, completed=(), fence=None):
        pending = status == "pending"
        registry = change.registry
        added_slots = None
        if token is not None:
            slot = uuid4().hex
            owner = ((fence.owner or row["portable_identity"]["registration_id"]) if fence else
                     _generation_owner(registry, row, signing_out_generation))
            registry = queue_revocation(registry, row, slot, token_type, owner)
            added_slots = {slot: {token_type: token}}
        if status == "local_only_forced":
            completed = {item["revocation_id"] for item in revocations_for(registry, row)}
        if completed:
            registry = without_revocations(registry, completed)
        kept_generation = signing_out_generation if (pending or keep_fence) else None
        state = {**row["auth_state"], "signing_out_generation": kept_generation,
                 "expires_at": None, "refresh_at": None, "has_refresh": False, "reauthorize": False,
                 "disconnect_pending": pending,
                 "revocation_status": status, "revocation_error": error,
                 "revocation_endpoint": endpoint or row["auth_state"]["revocation_endpoint"]}
        provider = self._provider_state(change.registry)
        if provider["active_ref_id"] == row["ref_id"]:
            provider = {**provider, "active_ref_id": None}
        updated = version_entry({**row, "auth_state": state, "slot_id": None, "parts": []}, row)
        self._commit(change, provider=provider, row=updated, added_slots=added_slots, registry=registry)
        return updated

    def _finish_slotless_disconnect(self, change, row, generation, *, force_local, keep_fence=False):
        state = row["auth_state"]
        status = state["revocation_status"]
        cur_gen = state["signing_out_generation"]
        newer_fence = cur_gen is not None and cur_gen > generation
        effective_keep = keep_fence or newer_fence
        effective_gen = cur_gen if newer_fence else generation
        if cur_gen == generation:
            cleared = (
                effective_gen
                if effective_keep
                else (None if cur_gen == generation else cur_gen)
            )
            provider = self._provider_state(change.registry)
            if provider["active_ref_id"] == row["ref_id"]:
                provider = {**provider, "active_ref_id": None}
            updated = version_entry({**row, "auth_state": {
                **state, "signing_out_generation": cleared, "revocation_status": status,
            }}, row)
            self._commit(change, provider=provider, row=updated)
        return status

    def stage_fenced_disconnect(self, identifier, generation, *, force_local=False):
        """Immediately remove active token access for a fenced registration while keeping its fence."""
        ref = self._ref(identifier)
        with self.store.changing_registration(identifier):
            with self.store.changing(metadata_only=True) as change:
                row = change.get_entry(ref)
                if row is None:
                    return "local_only_forced" if force_local else "revoked"
                if row["slot_id"] is None and not row["auth_state"]["disconnect_pending"]:
                    return self._finish_slotless_disconnect(
                        change, row, generation, force_local=force_local, keep_fence=True,
                    )
            with self.store.changing() as change:
                row = change.get_entry(ref)
                if row is None:
                    return "local_only_forced" if force_local else "revoked"
                state = row["auth_state"]
                cur_gen = state["signing_out_generation"]
                newer_fence = cur_gen is not None and cur_gen > generation
                effective_gen = cur_gen if newer_fence else generation
                if row["slot_id"] is not None:
                    if (cur_gen or 0) < generation:
                        return "local_only_forced" if force_local else "revoked"
                    if force_local:
                        self._disconnect_state(
                            change, row, "local_only_forced",
                            signing_out_generation=effective_gen, keep_fence=True,
                        )
                        return "local_only_forced"
                    tokens = change.slots[row["slot_id"]]
                    token_type = "refresh_token" if "refresh_token" in tokens else "access_token"
                    self._disconnect_state(
                        change, row, "pending",
                        token_type=token_type, token=tokens[token_type],
                        signing_out_generation=effective_gen,
                    )
                    return "pending"
                if state["disconnect_pending"]:
                    if force_local:
                        self._disconnect_state(
                            change, row, "local_only_forced",
                            signing_out_generation=effective_gen, keep_fence=True,
                        )
                        return "local_only_forced"
                    return "pending"
                return self._finish_slotless_disconnect(
                    change, row, generation, force_local=force_local, keep_fence=True,
                )

    def revoke_fenced_registration(self, identifier, generation, *, force_local=False, keep_fence=False):
        """Revoke or clear one already-fenced registration without re-fencing."""
        return self._revoke_registration(
            identifier, generation, force_local=force_local, keep_fence=keep_fence,
        )

    @staticmethod
    def _revocation_requests(change, pending):
        requests = []
        for item in pending:
            key, hint = item["revocation_id"], item["token_hint"]
            slot = change.registry["revocable_tokens"][key]["slot_id"]
            requests.append((key, hint, change.slots[slot][hint]))
        return requests

    def drain_abandoned_grants(self, identifier, owner, *, force_local):
        """Drain an unbound exchange without signing out the account it resolved to."""
        with self.store.changing_registration(identifier):
            with self.store.changing() as change:
                row = change.get_entry(self._ref(identifier))
                if row is None or row["slot_id"] is None:
                    # Its own disconnect took over the grants.
                    return True
                requests = self._revocation_requests(change, abandoned_grants(change.registry, row, owner))
                active = change.slots[row["slot_id"]]
            # Keep the registration lock through HTTP. An existing retry can
            # match the active slot even after a restart or a peer's login.
            completed = {key for key, hint, token in requests
                         if force_local or token in active.values() or self._revoke(row, hint, token)[1] is None}
            if completed:
                with self.store.changing() as change:
                    change.commit(without_revocations(change.registry, completed))
            return len(completed) == len(requests)

    def _revoke_registration(self, identifier, generation, *, force_local=False, keep_fence=False):
        ref = self._ref(identifier)
        with self.store.changing_registration(identifier):
            # Drain any in-flight exchange and settle slotless rows without opening secrets.
            with self.store.changing(metadata_only=True) as change:
                row = change.get_entry(ref)
                if row is None:
                    return "local_only_forced" if force_local else "revoked"
                if row["slot_id"] is None and not row["auth_state"]["disconnect_pending"]:
                    return self._finish_slotless_disconnect(
                        change, row, generation, force_local=force_local, keep_fence=keep_fence,
                    )
            with self.store.changing() as change:
                row = change.get_entry(ref)
                if row is None:
                    return "local_only_forced" if force_local else "revoked"
                state = row["auth_state"]
                current = state["signing_out_generation"]
                newer = current is not None and current > generation
                effective = current if newer else generation
                if row["slot_id"] is not None and (current or 0) < generation:
                    return "local_only_forced" if force_local else "revoked"
                if force_local:
                    self._disconnect_state(
                        change, row, "local_only_forced", signing_out_generation=effective,
                        keep_fence=keep_fence or newer,
                    )
                    return "local_only_forced"
                if row["slot_id"] is not None:
                    tokens = change.slots[row["slot_id"]]
                    hint = "refresh_token" if "refresh_token" in tokens else "access_token"
                    row = self._disconnect_state(
                        change, row, "pending", token_type=hint, token=tokens[hint],
                        signing_out_generation=effective,
                    )
                # The durable registry now names every slot. Release the store lock
                # before HTTP, keeping only the registration's single-flight lock.
                requests = self._revocation_requests(change, revocations_for(change.registry, row))
            completed = set()
            failure = endpoint = None
            for key, hint, token in requests:
                endpoint, error = self._revoke(row, hint, token)
                if error:
                    failure = error
                else:
                    completed.add(key)
            with self.store.changing() as change:
                latest = change.get_entry(ref)
                if latest is None or latest["slot_id"] is not None:
                    return "pending_remote_confirmation" if failure else "revoked"
                current = latest["auth_state"]["signing_out_generation"]
                newer = current is not None and current > generation
                self._disconnect_state(
                    change, latest, "pending" if failure else "revoked",
                    error=failure, endpoint=endpoint, completed=completed,
                    signing_out_generation=current if (keep_fence or newer) else None,
                    keep_fence=keep_fence or newer,
                )
            return "pending_remote_confirmation" if failure else "revoked"

    def logout(self, *, registration_id=None, force_local=False, on_fenced=None):
        identifier, generation = self._fence_disconnect(registration_id)
        cancel_fenced_logins(self.store, on_fenced, LogoutFence(identifier, generation))
        if generation is None:
            return "local_only_forced" if force_local else "revoked"
        # Drain any in-flight unknown-identity exchange before releasing the unbound lock.
        with self.store.changing_registration(self._unbound_lock_id):
            registry = self.store.registry()
            accounts = self._accounts(registry)
            # An exchange started before the fence can resolve to an active
            # bystander. Only its abandoned token belongs to this logout.
            abandoned = [
                row["portable_identity"]["registration_id"]
                for row in accounts.values() if abandoned_grants(registry, row, identifier)
            ]
            drained = [
                row["portable_identity"]["registration_id"]
                for row in accounts.values()
                if (row["slot_id"] is None and row["auth_state"]["disconnect_pending"]
                    and (row["auth_state"]["signing_out_generation"] == generation
                         if identifier is not None
                         else (row["auth_state"]["signing_out_generation"] or 0) >= generation))
            ]
        targets = [*([] if identifier is None else [identifier]),
                   *(item for item in drained if item != identifier)]
        if abandoned and identifier is not None:
            self.stage_fenced_disconnect(identifier, generation, force_local=force_local)
        pending = False
        for account in sorted(abandoned):
            if not self.drain_abandoned_grants(account, identifier, force_local=force_local):
                pending = True
        results = [
            self._revoke_registration(target, generation, force_local=force_local,
                                      keep_fence=pending and target == identifier)
            for target in targets
        ]
        if pending or "pending_remote_confirmation" in results:
            return "pending_remote_confirmation"
        return results[0] if len(results) == 1 else ("local_only_forced" if force_local else "revoked")

    def _revoke(self, row, token_type, token):
        endpoint = None
        try:
            endpoint = row["auth_state"]["revocation_endpoint"] or (self._discovery or {}).get("revocation_endpoint")
            if endpoint is None:
                endpoint = self.discovery(allow_defaults=False, refresh=True).get("revocation_endpoint")
            if endpoint is None:
                return None, "The sign-in service did not provide a revocation endpoint."
            response = self._request(self._endpoint(endpoint), data={
                "client_id": row["portable_identity"]["client_id"],
                "token": token, "token_type_hint": token_type,
            })
        except SignInError:
            return endpoint, "Could not confirm disconnect with the sign-in service."
        if response.status_code == 200:
            return endpoint, None
        return endpoint, f"The sign-in service did not confirm disconnect (HTTP {response.status_code})."


class CallbackServer(HTTPServer):
    timeout = 0.2
    allow_reuse_address = False
    allow_reuse_port = False

    def __init__(self, address, handler):
        self._connection_lock = threading.Lock()
        self._connection = None
        self._closed = False
        super().__init__(address, handler)

    def handle_request(self):
        try:
            super().handle_request()
        except ValueError:
            # A cancellation can close the socket before the selector registers it.
            with self._connection_lock:
                if not self._closed:
                    raise

    def get_request(self):
        connection, address = super().get_request()
        with self._connection_lock:
            if self._closed:
                connection.close()
                raise OSError("Sign-in callback closed")
            self._connection = connection
            connection.settimeout(0.5)
        return connection, address

    def shutdown_request(self, request):
        with self._connection_lock:
            self._connection = None
            super().shutdown_request(request)

    def server_close(self):
        with self._connection_lock:
            self._closed = True
            if connection := self._connection:
                try:
                    connection.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
            super().server_close()

    def handle_error(self, request, client_address):
        # Callback errors must never print a URL, OAuth code or query string.
        pass


class Callback(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_GET(self):
        attempt = self.server.attempt
        hosts = self.headers.get_all("Host", ())
        status, text = attempt.callback(self.requestline.split()[1], hosts[0] if len(hosts) == 1 else None)
        self.send_response(status)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(text.encode())


class _LoginAttempt:
    def __init__(self, kernel, generation, bound, expires_in_seconds):
        self.kernel = kernel
        self.generation = generation
        self.bound = bound
        self.login_id = uuid4().hex
        self.deadline = time.monotonic() + expires_in_seconds
        self.expires_at = datetime.fromtimestamp(time.time() + expires_in_seconds).astimezone()
        self.lock = threading.Lock()
        self.status = "pending"
        self.cancelled_by = None
        self.error = None
        self.agent_name_hint = None

    def summary(self):
        return {"login_id": self.login_id, "expires_at": self.expires_at.isoformat()}

    def finish(self, status, error=None):
        if self.status == "pending":
            self.status, self.error = status, error

    def pending(self):
        if time.monotonic() >= self.deadline:
            self.finish("expired")
        return self.status == "pending"

    def cancel(self, fence=None):
        with self.lock:
            pending = self.pending()
            if pending:
                self.cancelled_by = fence
                self.finish("cancelled")
            self._close()
            return pending

    def _status_reply(self):
        self.pending()
        return {"login_id": self.login_id, "status": self.status,
                **({"login_error": self.error} if self.error else {})}

    def status_reply(self):
        with self.lock:
            return self._status_reply()

    def _failed(self, error):
        if self.pending():
            self.finish("failed", str(error) if isinstance(error, (SignInError, CustodyError)) else STORAGE_ERROR)


class PKCELoginAttempt(_LoginAttempt):
    def __init__(self, kernel, host, generation, bound, *, device_name=None):
        super().__init__(kernel, generation, bound, LOGIN_SECONDS)
        provider = kernel.provider
        authorize = kernel._endpoint(
            (kernel._discovery or {}).get("authorization_endpoint")
            or provider.default_endpoints.get("authorization_endpoint")
            or kernel._required_endpoint("authorization_endpoint")
        )
        self.state = secrets.token_urlsafe(32)
        self.nonce = secrets.token_urlsafe(32)
        self.verifier = secrets.token_urlsafe(48)
        self.code = None
        self.received_callback = False
        self.remote_message_id = None
        self.remote_finished = threading.Event()
        self.remote_reply = None
        try:
            self.listener = CallbackServer((CALLBACK_HOST, 0), Callback)
        except OSError:
            raise SignInError(f"Could not bind a local {provider.title} callback port.") from None
        self.listener.attempt = self
        self.authority = f"{CALLBACK_HOST}:{self.listener.server_port}"
        self.redirect_uri = f"http://{self.authority}{CALLBACK_PATH}"
        fields = kernel._resource({
            "client_id": (bound["client_id"] if bound else provider.client_id or provider.initial_client_id),
            "response_type": "code", "redirect_uri": self.redirect_uri,
            **({"scope": " ".join(provider.scopes)} if provider.scopes else {}),
            "state": self.state, "nonce": self.nonce, "code_challenge_method": "S256",
            "code_challenge": _base64url(hashlib.sha256(self.verifier.encode()).digest()),
        })
        if provider.client_registration == "dynamic":
            fields["ext_agent_host_id"] = host
            if bound is None:
                self.agent_name_hint = paths.agent_name_hint(device=device_name)
                fields["agent_name_hint"] = self.agent_name_hint
        self.auth_url = authorize + "?" + urlencode(fields)

    def start_reply(self):
        return {**self.summary(), "flow": "pkce_loopback", "supports_manual_callback": True,
                "auth_url": self.auth_url, "redirect_uri": self.redirect_uri}

    def expire(self):
        with self.lock:
            self.finish("expired")
            self._close()

    def _close(self):
        self.listener.server_close()
        self.code = None

    def _callback_fields(self, path, host):
        if not isinstance(path, str) or not re.fullmatch(r"[!-~]+", path) or "#" in path:
            return None
        try:
            uri = urlsplit(path)
            fields = parse_qs(uri.query, keep_blank_values=True, max_num_fields=24)
        except ValueError:
            return None
        state = fields.get("state", ())
        if (host != self.authority or uri.scheme or uri.netloc or uri.path != CALLBACK_PATH
                or len(state) != 1 or not hmac.compare_digest(state[0].encode(), self.state.encode())
                or any(len(values) != 1 for values in fields.values())):
            return None
        return {name: values[0] for name, values in fields.items()}

    def _claim(self, fields):
        self.received_callback = True
        provider = self.kernel.provider
        if "error" in fields:
            detail = (str(provider.bound_client_rejected())
                      if self.bound and fields["error"] in CLIENT_REJECTED
                      else f"{provider.title} did not authorize this sign-in.")
            self.finish("failed", detail)
            return None
        code = fields.get("code")
        issued = fields.get("client_id")
        client_id = self.bound["client_id"] if self.bound else provider.client_id or issued
        if not code or not provider.is_client_id(client_id) or (issued and issued != client_id):
            self.finish("failed", f"{provider.title} returned an incomplete sign-in.")
            return None
        return client_id, code

    def callback(self, path, host):
        fields = self._callback_fields(path, host)
        if fields is None:
            return 400, "Invalid sign-in callback."
        with self.lock:
            if not self.pending() or self.received_callback:
                return 409, "This sign-in callback has already been handled."
            self.code = self._claim(fields)
            if self.code is None:
                return 400, "Sign-in was refused. Return to the app."
            return 200, "Callback received. Return to the app to see the sign-in result."

    def complete_callback_url(self, callback_url, *, message_id):
        with self.lock:
            duplicate = message_id is not None and message_id == self.remote_message_id
        if duplicate:
            self.remote_finished.wait()
            with self.lock:
                return dict(self.remote_reply)
        if not isinstance(message_id, str) or not message_id:
            raise SignInError("This sign-in callback needs a message ID.")
        try:
            if (not isinstance(callback_url, str) or "#" in callback_url
                    or not re.fullmatch(r"[!-~]+", callback_url)):
                raise ValueError()
            url = urlsplit(callback_url)
            if (url.scheme != "http" or url.netloc != self.authority or url.username is not None
                    or url.password is not None or url.fragment or url.path != CALLBACK_PATH):
                raise ValueError()
            origin = urlunsplit(("", "", url.path, url.query, ""))
            fields = self._callback_fields(origin, url.netloc)
            if fields is None:
                raise ValueError()
        except ValueError:
            raise SignInError("Invalid sign-in callback.") from None
        with self.lock:
            duplicate = message_id == self.remote_message_id
            if not duplicate:
                if not self.pending() or self.received_callback:
                    raise SignInError("This sign-in callback has already been handled.")
                self.remote_message_id = message_id
                code = self._claim(fields)
        if duplicate:
            self.remote_finished.wait()
            with self.lock:
                return dict(self.remote_reply)
        try:
            self.listener.server_close()
            if code is not None:
                self.kernel.exchange(self, *code)
        except (SignInError, CustodyError, OSError) as error:
            with self.lock:
                self._failed(error)
        finally:
            with self.lock:
                self.remote_reply = self._status_reply()
                self.remote_finished.set()
        return dict(self.remote_reply)

    def wait(self):
        timer = threading.Timer(max(0, self.deadline - time.monotonic()), self.expire)
        timer.daemon = True
        timer.start()
        try:
            with self.listener:
                while True:
                    with self.lock:
                        if not self.pending() or self.remote_message_id is not None:
                            return
                        if self.code is not None:
                            client_id, code = self.code
                            self.code = None
                            break
                    self.listener.handle_request()
            self.kernel.exchange(self, client_id, code)
        except (SignInError, CustodyError, OSError) as error:
            with self.lock:
                if self.remote_message_id is None:
                    self._failed(error)
        finally:
            timer.cancel()


def _verification_url(value):
    if value:
        try:
            parsed = urlsplit(value)
            if (parsed.scheme == "https" and parsed.hostname and parsed.username is None
                    and parsed.password is None and not parsed.fragment
                    and all(ord(character) > 32 for character in value)):
                return value
        except ValueError:
            pass
    raise SignInError("The sign-in service returned an invalid verification URL.")


class DeviceCodeLoginAttempt(_LoginAttempt):
    def __init__(self, kernel, host, generation, bound, *, device_name=None):
        self.client_id = bound["client_id"] if bound else kernel.provider.client_id
        reply = kernel._json(kernel._required_endpoint("device_authorization_endpoint"), data=kernel._resource({
            "client_id": self.client_id, "scope": " ".join(kernel.provider.scopes),
        }), bound=bound is not None)
        self.device_code, self.user_code = (_text(reply, part) for part in ("device_code", "user_code"))
        self.verification_uri = _verification_url(_text(reply, "verification_uri"))
        self.verification_uri_complete = None
        if reply.get("verification_uri_complete") is not None:
            self.verification_uri_complete = _verification_url(_text(reply, "verification_uri_complete"))
        expires_in_seconds, interval_seconds = reply.get("expires_in"), reply.get("interval", 5)
        if (not self.device_code or not self.user_code or type(expires_in_seconds) is not int
                or not 0 < expires_in_seconds <= 86400
                or type(interval_seconds) is not int or interval_seconds <= 0):
            raise SignInError("The sign-in service returned an invalid device authorization.")
        super().__init__(kernel, generation, bound, expires_in_seconds)
        self.interval_seconds = interval_seconds
        self.cancelled = threading.Event()

    def start_reply(self):
        return {**self.summary(), "flow": "device_code", "supports_manual_callback": False,
                "user_code": self.user_code, "verification_uri": self.verification_uri,
                "verification_uri_complete": self.verification_uri_complete,
                "interval_seconds": self.interval_seconds}

    def _close(self):
        self.cancelled.set()

    def wait(self):
        delay_seconds = interval_seconds = self.interval_seconds
        try:
            token_url = self.kernel._required_endpoint("token_endpoint")
            while not self.cancelled.wait(min(delay_seconds, max(0, self.deadline - time.monotonic()))):
                lock_id = self.bound["registration_id"] if self.bound else self.kernel._unbound_lock_id
                with self.kernel.store.changing_registration(lock_id):
                    if not self.kernel._attempt_is_current(self):
                        return
                    received_at = time.time()
                    try:
                        response = self.kernel._request(token_url, data=self.kernel._resource({
                            "grant_type": DEVICE_GRANT, "device_code": self.device_code, "client_id": self.client_id,
                        }))
                    except SignInUnavailable:
                        delay_seconds = max(interval_seconds, min(60, delay_seconds * 2))
                        continue
                    status, grant = response.status_code, self.kernel._body(response) or {}
                    if status in (408, 429) or status >= 500:
                        delay_seconds = max(interval_seconds, min(60, delay_seconds * 2))
                        continue
                    if 200 <= status < 300:
                        self.kernel._accept_grant(
                            self, self.client_id, grant, received_at,
                            registration_locked=self.bound is not None,
                        )
                        return
                    error = grant.get("error")
                    if status == 400 and error in ("authorization_pending", "slow_down"):
                        if error == "slow_down":
                            interval_seconds += 5
                        delay_seconds = interval_seconds
                        continue
                    if status == 400 and error == "expired_token":
                        with self.lock:
                            self.finish("expired")
                        return
                    if status == 400 and self.bound and error in CLIENT_REJECTED:
                        raise self.kernel.provider.bound_client_rejected()
                    raise SignInError("Device sign-in was denied." if error == "access_denied"
                                      else "The sign-in service refused the device authorization.")
        except (SignInError, CustodyError, OSError) as error:
            with self.lock:
                self._failed(error)


class _InFlightStart:
    def __init__(self, request, cancel_epoch, sequence, registration_id, new_account):
        self.request = request
        self.cancel_epoch = cancel_epoch
        self.sequence = sequence
        self.registration_id = registration_id
        self.new_account = new_account
        self.superseded = False
        self.done = threading.Event()
        self.reply = None
        self.error = None


class LoginManager:
    """One active login per provider, with a bounded set of recent replies."""

    def __init__(self, kernel):
        self.kernel = kernel
        self.attempts = {}
        self.lock = threading.Lock()
        self._cancel_epoch = 0
        self._start_sequence = 0
        self._starting = []

    def start(self, registration_id=None, *, new_account=False, replace=False, message_id=None, device_name=None):
        request = message_id, registration_id, new_account, replace, device_name
        shared = None
        with self.lock:
            if message_id is not None:
                for previous, attempt in self.attempts.values():
                    if previous[0] == message_id:
                        if previous == request:
                            return attempt.start_reply()
                        raise SignInError("This message ID already started a different sign-in.")
                for item in self._starting:
                    if item.request[0] == message_id:
                        if item.request == request:
                            shared = item
                            break
                        raise SignInError("This message ID already started a different sign-in.")
            if shared is None:
                pending_attempt = self._pending_attempt()
                active_starting = [
                    item for item in self._starting
                    if item.cancel_epoch == self._cancel_epoch and not item.superseded
                ]
                if pending_attempt is not None or active_starting:
                    if not replace:
                        raise SignInError(f"A {self.kernel.provider.title} sign-in is already in progress.")
                    if registration_id is None and not new_account:
                        if active_starting:
                            latest = active_starting[-1]
                            registration_id = latest.registration_id
                            new_account = latest.new_account
                        elif pending_attempt is not None:
                            if bound := pending_attempt.bound:
                                registration_id = bound["registration_id"]
                            else:
                                new_account = True
                registration_id, new_account = self.kernel.resolve_login_target(registration_id, new_account)
                self._start_sequence += 1
                in_flight = _InFlightStart(
                    request, self._cancel_epoch, self._start_sequence, registration_id, new_account,
                )
                self._starting.append(in_flight)
        if shared is not None:
            shared.done.wait()
            if shared.error is not None:
                raise shared.error
            return dict(shared.reply)
        try:
            host, generation, bound = self.kernel.start_registration(registration_id, new_account)
            attempt_type = PKCELoginAttempt if self.kernel.provider.flow == "pkce_loopback" else DeviceCodeLoginAttempt
            # Keep the previous attempt available if preparing its replacement fails.
            attempt = attempt_type(self.kernel, host, generation, bound, device_name=device_name)
        except BaseException as error:
            with self.lock:
                self._starting.remove(in_flight)
                in_flight.error = error
                in_flight.done.set()
            raise
        with self.lock:
            self._starting.remove(in_flight)
            if in_flight.cancel_epoch != self._cancel_epoch or in_flight.superseded:
                attempt.cancel()
                error = SignInError("Sign-in was cancelled.")
                in_flight.error = error
                in_flight.done.set()
                raise error
            if current_pending := self._pending_attempt():
                current_pending.cancel()
            for other in self._starting:
                if other.sequence < in_flight.sequence:
                    other.superseded = True
            self.attempts[attempt.login_id] = request, attempt
            if len(self.attempts) > 8:
                del self.attempts[next(iter(self.attempts))]
            threading.Thread(target=attempt.wait, daemon=True, name="oauth-login").start()
            reply = attempt.start_reply()
            in_flight.reply = reply
            in_flight.done.set()
            return dict(reply)

    def find(self, login_id):
        with self.lock:
            entry = self.attempts.get(login_id)
            if entry is None:
                raise SignInError("This sign-in is no longer available. Start a new one.")
            return entry[1]

    def complete_callback_url(self, login_id, callback_url, *, message_id):
        attempt = self.find(login_id)
        if not isinstance(attempt, PKCELoginAttempt):
            raise SignInError("This sign-in uses a device code.")
        return attempt.complete_callback_url(callback_url, message_id=message_id)

    def cancel_all(self, fence=None):
        """Cancel local attempts and return bound exchanges for logout to drain."""
        bound = set()
        with self.lock:
            self._cancel_epoch += 1
            for _, attempt in self.attempts.values():
                if attempt.cancel(fence) and attempt.bound:
                    bound.add(attempt.bound["registration_id"])
        return bound

    def pending_ids(self):
        login = self.pending_login()
        return [login["login_id"]] if login else []

    def _pending_attempt(self):
        return next((attempt for _, attempt in reversed(self.attempts.values())
                     if attempt.status_reply()["status"] == "pending"), None)

    def pending_login(self):
        with self.lock:
            if attempt := self._pending_attempt():
                return attempt.start_reply()
        return None
