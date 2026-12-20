"""Connection setup backed by the shared credential store."""

import paths
from components.mcp_servers import auth as mcp_auth, listed as mcp_listed
from components.model import auth_providers, connect, servers
from custody import CredentialCatalog, CustodyError, STORAGE_LABELS

OAUTH_DELETE_REFUSAL = "OAuth accounts disconnect through Sign out (zero model logout)."


def status_for(store):
    summary = store.summary(check_storage=True)
    label = STORAGE_LABELS[summary["storage_backend"]]
    status = f"Credential store: {summary['count']} saved ({label})."
    return {**summary, "status": status}


def catalog_for(store, *, delete_entry=None):
    def inference_ready(row):
        if row.get("owner") == "mcp":
            return mcp_auth.is_oauth_ready(row)
        adapter = auth_providers.PROVIDERS.get(row["portable_identity"]["provider"])
        return adapter is not None and adapter.provider.not_ready_reason(row) is None

    return CredentialCatalog(store.directory, delete_entry=delete_entry or store.delete,
                             inference_ready=inference_ready)


def oauth_delete_refusal(row):
    if row.get("owner") == "mcp":
        return f"OAuth accounts disconnect through Sign out (zero mcp logout {row['target']})."
    return OAUTH_DELETE_REFUSAL


def connection_binding(labels, *, mcp_servers_file=None):
    owner, ref_id, name = labels["owner"], labels["ref_id"], labels["target"]
    if owner == "model":
        if not (ref_id == servers.credential_ref(name) and labels["kind"] == "api_key"
                and labels["parts"] == ["api_key"]):
            raise CustodyError("A model connection uses model:<server>, kind api_key and part api_key.")
        entry = servers.table().get(name)
        if entry is None or entry.get("auth") is not None:
            raise CustodyError("Choose a configured model API-key server.")
        url = servers.credential_url(entry["url"])
        if labels["url"] != url:
            raise CustodyError(f"The configured API URL for {name} is {url}. Open a new request for that URL.")
        return "model", name, url
    if owner == "mcp":
        if not (ref_id == mcp_auth.credential_ref(name) and labels["kind"] == "service_secret"
                and labels["parts"]):
            raise CustodyError(
                "An MCP server credential uses mcp:<server>, kind service_secret and referenced variable parts."
            )
        entry = mcp_listed.read(mcp_servers_file or paths.mcp_servers_file()).named(name)
        if entry is None:
            raise CustodyError("Choose a listed MCP server.")
        allowed = mcp_listed.referenced_vars(entry)
        if not allowed or not set(labels["parts"]).issubset(allowed):
            names = ", ".join(sorted(allowed)) or "none"
            raise CustodyError(f"MCP server {name} only references credentials: {names}.")
        if entry.url and (set(labels["parts"]) & mcp_listed.header_referenced_vars(entry)):
            try:
                mcp_auth.check_secret_transport_url(entry)
            except mcp_auth.McpAuthError as error:
                raise CustodyError(str(error)) from None
        canonical = mcp_auth.recipient_url(entry)
        if entry.url:
            if labels["url"] != canonical:
                raise CustodyError(
                    f"The configured URL for MCP server {name} is {canonical}. Open a new request for that URL."
                )
        else:
            if labels["url"] not in ("", canonical):
                raise CustodyError(
                    f"The configured command for MCP server {name} changed. Open a new request for it."
                )
        return "mcp", name, canonical
    raise CustodyError("Masked connection setup is available for model API-key servers and MCP servers.")


def model_binding(labels):
    owner, name, url = connection_binding(labels)
    if owner != "model":
        raise CustodyError("Masked connection setup is available for model API-key servers.")
    return name, url


def expected_entry(previous):
    return {
        "expected_revision": previous["revision"] if previous else None,
        "expected_slot_id": previous.get("slot_id") if previous else None,
    }


def check_expected(previous, spec):
    if any(spec[field] != value for field, value in expected_entry(previous).items()):
        raise CustodyError("The credential changed after approval. Open a new request.")


def delete_approved(catalog, ref_id, spec):
    if not isinstance(spec, dict) or ref_id != spec.get("ref_id"):
        raise CustodyError("Deleting a credential requires approval for its current entry.")

    def validate(entry):
        if entry is None:
            raise CustodyError("That credential is no longer saved.")
        if entry["kind"] == "oauth":
            raise CustodyError(oauth_delete_refusal(entry))
        check_expected(entry, spec)

    guard = (
        paths.changing(paths.mcp_servers_file())
        if ref_id.startswith("mcp:")
        else connect.changing_models()
    )
    with guard:
        catalog.delete(ref_id, validate=validate)
