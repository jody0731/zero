"""OAuth providers and the model transport each grant is allowed to use."""

import re
from dataclasses import dataclass
from functools import lru_cache
from hashlib import sha256

import httpx2

import paths
from core.llm import ModelAuthorizationError
from custody import AuthKernel, AuthProvider, CustodyError, CustodyStore, SignInError, SignInUnavailable
from components.model.providers import compatible, openai
from components.model.providers.source import Documents

PREVIEW_HEADER = {"x-openai-chatpass-test": "codex-direct"}


class AuthorizationError(ModelAuthorizationError, httpx2.RequestError):
    """The active grant refused this model request before it was sent."""


@dataclass(frozen=True, eq=False)
class ModelAuthAdapter:
    provider: AuthProvider
    server_name: str
    tool_namespace: str | None = None

    @property
    def auth_id(self):
        return self.provider.provider_id

    @property
    def title(self):
        return self.provider.title

    @property
    def fixed_connection(self):
        return f"The {self.title} subscription server has a fixed connection."

    def matches_connection(self, name, entry):
        return (name == self.server_name and entry.get("auth") == self.auth_id
                and entry.get("url") == self.provider.resource and entry.get("key_env") is None
                and entry.get("responses_url") is None and entry.get("api") is None
                and entry.get("reply_api") == "responses" and entry.get("billing") == "subscription"
                and entry.get("tool_namespace") == self.tool_namespace
                and not any(line.get("reply_api") for line in entry.get("models", {}).values()))

    def models_directory(self, kernel, registration_id, documents=None):
        allowed = {self.provider.resource + "/models"}
        if self is OPENAI_SIWC:
            allowed.add(openai.CODEX_DIRECTORY)

        def authorize(request):
            if request.method != "GET" or str(request.url) not in allowed:
                raise AuthorizationError(f"{self.title} credentials are scoped to its model directory.",
                                         request=request)
            _, bearer = kernel.access(registration_id=registration_id)
            request.headers["Authorization"] = f"Bearer {bearer}"

        with kernel.http(event_hooks={"request": [authorize]}) as client:
            if self is not OPENAI_SIWC:
                return compatible.listing(client, self.provider.resource, documents or Documents())
            return openai.listing(client, self.provider.resource, documents or Documents(),
                                  subscription=True)

    def responses_client(self, kernel, registration_id, bearer, timeout_seconds):
        from openai import OpenAI

        resource = self.provider.resource

        def authorize(request):
            if request.method != "POST" or str(request.url) != resource + "/responses":
                raise AuthorizationError(f"{self.title} credentials are scoped to Responses.", request=request)
            try:
                _, current = kernel.access(registration_id=registration_id)
            except SignInUnavailable as error:
                raise httpx2.RequestError(str(error), request=request) from None
            except (SignInError, CustodyError) as error:
                raise AuthorizationError(str(error), request=request) from None
            request.headers.update(self.provider.extra_request_headers)
            for header in ("OpenAI-Organization", "OpenAI-Project"):
                request.headers.pop(header, None)
            request.headers["Authorization"] = f"Bearer {current}"

        transport = kernel.http(timeout_seconds=timeout_seconds, event_hooks={"request": [authorize]})
        client = OpenAI(base_url=resource, api_key="none", max_retries=0,
                        timeout=timeout_seconds, http_client=transport)
        client.oauth_registration_id = registration_id
        client.oauth_credential_digest = sha256(bearer.encode()).digest()
        return client


def _workspace(claims):
    auth = claims.get("https://api.openai.com/auth")
    for row in (claims, auth if isinstance(auth, dict) else {}):
        for name in ("workspace_id", "organization_id", "org_id", "chatgpt_account_id"):
            value = row.get(name)
            if isinstance(value, str) and value.strip():
                return value
    return None


def _direct_plan_scope(scopes):
    return bool({"chatgpt.tokens.use.direct", "chatpass.enable.request.direct"}.intersection(scopes))


_ISSUER = "https://auth.openai.com"
OPENAI_SIWC = ModelAuthAdapter(
    provider=AuthProvider(
        provider_id="openai_siwc",
        title="ChatGPT",
        flow="pkce_loopback",
        issuer=_ISSUER,
        discovery_url=_ISSUER + "/.well-known/openid-configuration",
        resource="https://api.openai.com/v1",
        default_endpoints={
            "authorization_endpoint": _ISSUER + "/api/accounts/authorize",
            "token_endpoint": _ISSUER + "/api/accounts/oauth/token",
            "jwks_uri": _ISSUER + "/.well-known/jwks.json",
        },
        scopes=("openid", "email", "profile", "resource.invoke", "chatgpt.tokens.use.direct", "offline_access"),
        inference_scopes=frozenset({"resource.invoke"}),
        inference_scope_check=_direct_plan_scope,
        inference_permission="ChatGPT plan usage",
        client_registration="dynamic",
        initial_client_id="dynamic_agent_client",
        client_id_pattern=re.compile(r"oaiapp_[A-Za-z0-9_-]+"),
        extra_request_headers=PREVIEW_HEADER,
        workspace_claim_extractor=_workspace,
    ),
    server_name="openai_chatgpt",
    tool_namespace="zero",
)

PROVIDERS: dict[str, ModelAuthAdapter] = {OPENAI_SIWC.auth_id: OPENAI_SIWC}


def server_adapter(name):
    return next((adapter for adapter in PROVIDERS.values() if adapter.server_name == name), None)


@lru_cache(maxsize=16)
def _kernel(adapter, directory):
    return AuthKernel(adapter.provider, CustodyStore(directory), owner="model", target=adapter.server_name)


def kernel_for(adapter):
    return _kernel(adapter, paths.custody_dir())
