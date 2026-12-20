"""The masked model-credential lifecycle through the server and the tool."""

import copy
import json
from types import SimpleNamespace

import httpx2
import pytest

import paths
from components.model import connect, servers
from components.credentials.hooks import CredentialInput
from components.credentials.store import catalog_for, delete_approved, expected_entry
from components.credentials.tool import CANCELLED, SAVED, credentials, problems
from core import entries
from custody import CustodyError, CustodyStore
from dev.evalkit.scripted import ScriptedModel
from protocol import version
from dev.tests.model.test_siwc import account_entry, install_account, make_kernel
from server import replies
from server.server import Server
from server.services import Refused
from test_park import go, parking
from test_runtime import send

TARGET = "primary"
URL = "https://primary.example.test/v1"
REF = f"model:{TARGET}"
SECRET = "fixture-model-private-8412"


def configure(url=URL):
    paths.models_file().write_text(
        f'[{TARGET}]\nurl = "{url}"\nkey_env = "PRIMARY_FIXTURE_KEY"\ncontext_window = 32768\n'
        '[ollama]\ncontext_window = 32768\n'
    )


def input_form():
    return {
        "title": "Model-proposed title",
        "instructions": "Copy the key from the provider's connection settings.",
        "fields": [{"part": "api_key", "label": "API key",
                    "instructions": "Copy the full API key value."}],
    }


def form(action="add"):
    return {"action": action, "labels": servers.credential_labels(TARGET, URL),
            "input_form": input_form()}


def parked_model(call):
    return ScriptedModel([{"tools": [("credentials", call)]}, {"content": "Done."}])


def park(runtime, mode="full"):
    sid = send(runtime, "setup", mode=mode)["session"]
    go(runtime)
    ask = runtime.store.open_ask(sid)
    return sid, ask


def answer(sid, ask, key=SECRET):
    return {"message": "credentials/answer", "id": "fixture-answer", "session": sid,
            "ask": ask["id"], "source": "cli", "values": {"api_key": key}}


def test_masked_answer_reaches_only_the_bound_connector(parking, monkeypatch):
    configure()
    monkeypatch.delenv("PRIMARY_FIXTURE_KEY", raising=False)
    model = parked_model(form())
    runtime = parking({"setup": model})
    try:
        sid, ask = park(runtime, mode="readOnly")
        assert ask["kind"] == "secret"
        assert ask["about"] == f"Model server {TARGET} at {URL}"
        assert ask["why"] == input_form()["instructions"]
        assert "Copy the full API key" in ask["choice_labels"]
        row = replies.ask_row(ask)
        assert "machine-local 0600 file" in row["storage_notice"]
        with pytest.raises(Refused, match="masked form"):
            send(runtime, SECRET, session=sid, reply_to=ask["id"])
        server = Server(runtime, runtime.paths)
        request = answer(sid, ask)
        assert server.reply_to("credentials/answer", request, version.PROTOCOL) == {"ok": True, "saved": True}
        go(runtime)
        assert servers.api_key(servers.find(TARGET)) == SECRET
        assert server.reply_to("credentials/answer", {**request, "values": {"api_key": "ignored"}}, version.PROTOCOL) == {
            "ok": True, "saved": True,
        }
        assert servers.api_key(servers.find(TARGET)) == SECRET
        assert SECRET not in repr(model.calls)
        assert runtime.store.session(sid)["state"] == "idle"
        hits = [path for path in runtime.paths.home.rglob("*") if path.is_file()
                and SECRET.encode() in path.read_bytes()]
        assert hits == [paths.auth_local_file()]
    finally:
        runtime.stop()


def test_credentials_and_models_share_external_custody(parking, tmp_path, monkeypatch):
    shared = tmp_path / "shared" / "custody"
    monkeypatch.setenv(paths.CUSTODY_DIR_ENV, str(shared))
    configure()
    runtime = parking({"setup": parked_model(form())})
    try:
        kernel = make_kernel()
        identifier = install_account(kernel)
        service = runtime.services["credentials"]
        assert runtime.paths.custody == service.store.directory == kernel.store.directory == shared
        oauth_entry, = service.catalog.list_entries()
        assert oauth_entry["ref_id"].endswith(identifier) and oauth_entry["signed_in"]
        assert {"slot_id", "revocation_slot_id", "auth_state", "signing_out_generation"}.isdisjoint(oauth_entry)

        sid, ask = park(runtime)
        assert Server(runtime, runtime.paths).reply_to("credentials/answer", answer(sid, ask), version.PROTOCOL)["saved"]
        assert servers.api_key(servers.find(TARGET)) == SECRET
        assert not paths.custody_dir(runtime.paths.home).exists()
        assert SECRET not in repr(service.catalog.list_entries())
    finally:
        runtime.stop()


@pytest.mark.parametrize("change", ["url", "revision", "recreated_revision", "invalid_key"])
def test_save_rechecks_the_parked_model_binding(parking, change):
    configure()
    connect.set_key(TARGET, "original")
    runtime = parking({"setup": parked_model(form("update"))})
    try:
        sid, ask = park(runtime)
        if change == "url":
            configure("https://elsewhere.example.test/v1")
        elif change == "revision":
            connect.set_key(TARGET, "rotated")
        elif change == "recreated_revision":
            connect.set_key(TARGET, None)
            connect.set_key(TARGET, "rotated")
        key = "broken\nkey" if change == "invalid_key" else SECRET
        from core import attribution
        from server.services import Principal

        user = Principal(actor=attribution.DEFAULT_USER_ACTOR)
        with pytest.raises(Refused, match="changed|one line|configured API URL"):
            runtime.services["credentials"].answer(answer(sid, ask, key), principal=user)
        assert CustodyStore().get_secret(REF)["api_key"] != SECRET
        assert runtime.store.open_ask(sid)["id"] == ask["id"]
    finally:
        runtime.stop()


@pytest.mark.parametrize("legacy", [False, True])
def test_cancel_and_retry_after_restart(parking, monkeypatch, legacy):
    configure()
    model = parked_model(form())
    runtime = parking({"setup": model})
    sid, ask = park(runtime)
    if not legacy:
        CustodyStore().save("add", form()["labels"], {"api_key": SECRET}, ask_id=ask["id"])
    runtime.stop()
    runtime = parking({"setup": model})
    try:
        go(runtime)
        restored = runtime.store.open_ask(sid)
        assert restored["storage_notice"] == ask["storage_notice"]
        from core import attribution
        from server.services import Principal

        user = Principal(actor=attribution.DEFAULT_USER_ACTOR)
        if legacy:
            original = entries.thaw
            def old_spec(value):
                data = original(value)
                if isinstance(data, dict) and "canonical_endpoint_url" in data:
                    return {"action": data["action"], "labels": data["labels"]}
                return data
            monkeypatch.setattr(entries, "thaw", old_spec)
            with pytest.raises(Refused, match="Cancel this private input"):
                runtime.services["credentials"].answer(answer(sid, ask), principal=user)
        reply = runtime.services["credentials"].answer({
            "session": sid, "ask": ask["id"], "cancel": True,
        }, principal=user)
        assert reply == {"ok": True, "saved": not legacy}
        go(runtime)
        assert runtime.store.session(sid)["state"] == "idle"
        assert (CustodyStore().get_secret(REF) is not None) == (not legacy)
    finally:
        runtime.stop()


@pytest.mark.parametrize("change", [False, True])
def test_delete_requires_approval_for_the_same_entry(parking, change):
    configure()
    connect.set_key(TARGET, SECRET)
    runtime = parking({"setup": parked_model({"action": "delete", "ref_id": REF})})
    try:
        sid, ask = park(runtime)
        assert ask["kind"] == "permission" and REF in ask["about"] and URL in ask["about"]
        assert CustodyStore().get_secret(REF) == {"api_key": SECRET}
        if change:
            connect.set_key(TARGET, "replacement")
        send(runtime, "yes", session=sid, reply_to=ask["id"], choice="yes")
        go(runtime)
        remaining = CustodyStore().get_secret(REF)
        assert remaining == ({"api_key": "replacement"} if change else None)
    finally:
        runtime.stop()


@pytest.mark.parametrize("drift", ["url_changed", "server_removed"])
def test_delete_allows_stale_or_removed_model_credentials(parking, drift):
    configure()
    connect.set_key(TARGET, SECRET)
    if drift == "url_changed":
        configure("https://moved.example.test/v1")
    else:
        paths.models_file().write_text('[ollama]\ncontext_window = 32768\n')
    runtime = parking({"setup": parked_model({"action": "delete", "ref_id": REF})})
    try:
        sid, ask = park(runtime)
        assert ask["kind"] == "permission" and REF in ask["about"] and URL in ask["about"]
        send(runtime, "yes", session=sid, reply_to=ask["id"], choice="yes")
        go(runtime)
        assert CustodyStore().entries().get(REF) is None
        assert CustodyStore().get_secret(REF) is None
    finally:
        runtime.stop()


def test_delete_uses_injected_keyring_store(parking):
    from test_custody import MemoryKeyring

    configure()
    runtime = parking({"setup": parked_model({"action": "delete", "ref_id": REF})})
    service = runtime.services["credentials"]
    service.store = CustodyStore(service.store.directory, keyring=MemoryKeyring())
    service.store.save("add", servers.credential_labels(TARGET, URL), {"api_key": SECRET})
    try:
        sid, ask = park(runtime)
        assert ask["kind"] == "permission" and REF in ask["about"]
        send(runtime, "yes", session=sid, reply_to=ask["id"], choice="yes")
        go(runtime)
        assert service.store.entries().get(REF) is None
        assert service.store.get_secret(REF) is None
    finally:
        runtime.stop()


@pytest.mark.parametrize("field,invalid", [
    ("owner", "system"), ("ref_id", "other:primary"), ("parts", ["password"]),
    ("kind", "oauth"), ("target", "not-configured"), ("url", URL + "?other=1"),
])
def test_only_a_configured_model_api_key_opens_the_masked_form(parking, field, invalid):
    configure()
    args = form()
    args["labels"][field] = invalid
    if field == "parts":
        args["input_form"]["fields"][0]["part"] = invalid[0]
    runtime = parking({"setup": parked_model(args)})
    try:
        _, ask = park(runtime)
        assert ask is None and not paths.auth_file().exists()
    finally:
        runtime.stop()


def test_pagination_and_exact_lookup_use_metadata_only():
    from custody import CredentialCatalog

    for number in reversed(range(51)):
        name = f"server-{number:02d}"
        CustodyStore().save("add", servers.credential_labels(name, URL), {"api_key": SECRET})
    catalog = CredentialCatalog()
    first = json.loads(credentials("list", credentials=catalog))
    assert (first["total"], first["offset"], first["limit"], first["has_more"]) == (51, 0, 50, True)
    last = json.loads(
        credentials("list", offset=50, owner="model", query="PRIMARY.EXAMPLE", credentials=catalog))
    assert last["entries"][0]["ref_id"] == "model:server-50" and not last["has_more"]
    assert credentials("get", ref_id="MODEL:server-50", credentials=catalog).failed
    assert SECRET not in credentials("get", ref_id="model:server-50", credentials=catalog)


def test_credentials_project_api_keys_and_oauth_and_refuse_oauth_deletion(parking):
    configure()
    kernel = make_kernel(transport=httpx2.MockTransport(lambda request: httpx2.Response(503)))
    identifier = install_account(kernel)
    saved = account_entry(kernel, identifier)
    ref_id = saved["ref_id"]
    connect.set_key(TARGET, SECRET)
    runtime = parking({})
    try:
        service = runtime.services["credentials"]
        catalog = service.catalog
        model_reply = json.loads(credentials("list", owner="model", credentials=catalog))
        wire_reply = Server(runtime, runtime.paths).answer({"message": "credentials/list", "owner": "model"})
        assert wire_reply == {"ok": True, **model_reply}
        api_key, oauth_account = model_reply["entries"]
        assert api_key["kind"] == "api_key" and api_key["ref_id"] == REF
        assert oauth_account["kind"] == "oauth" and oauth_account["ref_id"] == ref_id
        assert oauth_account["signed_in"] and oauth_account["inference_ready"]
        assert oauth_account["account_label"] == saved["auth_state"]["account_label"]
        for row in model_reply["entries"]:
            assert json.loads(credentials("get", ref_id=row["ref_id"], credentials=catalog)) == row
        assert all(marker not in repr(wire_reply) for marker in (
            SECRET, "fixture-bearer", "fixture-refresh", "slot_id", "revocation_slot_id",
            "signing_out_generation", "auth_state", "portable_identity",
        ))
        assert not Server(runtime, runtime.paths).answer({"message": "credentials/list", "limit": 51})["ok"]
        assert service.list_credentials({"query": "ACCOUNT SUBJECT", "limit": 1})["entries"] == [oauth_account]
        call = SimpleNamespace(name="credentials", args={"action": "delete", "ref_id": ref_id}, notes={})
        refusal = "OAuth accounts disconnect through Sign out (zero model logout)."
        assert CredentialInput(service.store, service.changed).approve(call).reason == refusal
        assert call.notes == {}
        with pytest.raises(CustodyError) as rejected:
            delete_approved(catalog, ref_id, {"ref_id": ref_id, **expected_entry(saved)})
        assert str(rejected.value) == refusal
        assert account_entry(kernel, identifier) == saved
    finally:
        runtime.stop()
        runtime.store.close()


def test_model_facing_credentials_copy_is_verbatim():
    definition = credentials.declared["schema"]["function"]
    assert definition["description"] == (
        "Manage connection credentials. Connectors obtain saved values directly from the credential store. "
        "list and get return metadata. add and update open a masked form and return a receipt. "
        "delete requests approval to remove an API key. OAuth accounts use Sign in and Sign out."
    )
    properties = definition["parameters"]["properties"]
    assert {field: rules["description"] for field, rules in properties.items()} == {
        "action": "Operation to run on the credential store",
        "ref_id": "Exact credential reference for get or delete",
        "query": "Case-insensitive substring filter for list",
        "owner": "Exact credential owner filter for list",
        "offset": "How many matching entries to pass over, default 0",
        "limit": "Page size from 1 to 50, default 50",
        "labels": "For add or update: non-secret metadata and part names",
        "input_form": "For add or update: the user's masked form",
    }
    assert properties["action"]["enum"] == ["list", "get", "add", "update", "delete"]
    assert SAVED == "Credential saved. ZERO's connector can use it for the configured connection."
    assert CANCELLED == "Credential input cancelled. The requested connection setup did not finish."

    kernel = make_kernel(transport=httpx2.MockTransport(lambda request: httpx2.Response(503)))
    identifier = install_account(kernel)
    hook = CredentialInput(kernel.store, lambda target: None)
    session = SimpleNamespace(tool_context={"credentials": catalog_for(kernel.store)})
    ending = ("The credentials tool takes secret values through a separate user input form. "
              "Connectors supply those values directly to the configured recipients.\n\n")
    assert hook.system_prompt(session) == "\nCredentials: 1 saved (machine-local 0600 file). " + ending
    assert kernel.logout(registration_id=identifier) == "pending_remote_confirmation"
    assert hook.system_prompt(session) == (
        "\nCredentials: 1 saved (machine-local 0600 file; 1 disconnect pending remote confirmation). " + ending
    )


@pytest.mark.parametrize("change", [
    {"input_form": {"title": 1}},
    {"input_form": {"title": "Setup", "instructions": "Copy it", "fields": None}},
    {"labels": None},
    {"ref_id": "mismatched"},
])
def test_private_form_contract_rejects_invalid_shapes(change):
    args = copy.deepcopy(form())
    args.update(change)
    assert problems(args)


def test_cli_renders_the_storage_notice_and_masks_the_value(monkeypatch):
    from apps.cli.commands import credentials_answer_command
    from apps.cli.main import parser_for

    ask = {"kind": "secret", "id": "fixture", "about": f"{TARGET} at {URL}",
           "why": input_form()["instructions"], "choices": ["api_key"],
           "choice_labels": {"api_key": "API key\nCopy the complete value."},
           "storage_notice": "Saved in a machine-local 0600 file."}
    sent, output = [], []
    monkeypatch.setattr("getpass.getpass", lambda _: SECRET)

    def answer(session, ask, *, values, cancel):
        sent.append({"session": session, "ask": ask, "values": values.copy(), "cancel": cancel})
        return {"ok": True, "saved": True}

    connection = SimpleNamespace(
        sessions=lambda: [{"id": "session-test", "ask": ask}], credentials_answer=answer)
    _, args = parser_for(["credentials", "answer", "session-test"])
    credentials_answer_command(connection, args, output.append)
    assert ask["storage_notice"] in "".join(output)
    assert SECRET not in "".join(output)
    assert sent[0]["values"] == {"api_key": SECRET}


def test_mcp_service_secret_masked_flow_delete_and_oauth_readiness(parking):
    from components.mcp_servers import listed as mcp_listed

    mcp_url = "https://mcp.example.test/sse"
    mcp_listed.add(
        mcp_listed.Entry(
            name="docs",
            url=mcp_url,
            transport="sse",
            headers={"Authorization": "Bearer ${DOCS_TOKEN}"},
        ),
        paths.mcp_servers_file(),
    )
    mcp_labels = {
        "ref_id": "mcp:docs",
        "kind": "service_secret",
        "owner": "mcp",
        "target": "docs",
        "label": "MCP server docs",
        "url": mcp_url,
        "sites": ["mcp.example.test"],
        "username": "",
        "description": "Secrets for MCP server docs",
        "parts": ["DOCS_TOKEN"],
    }
    mcp_form = {
        "action": "add",
        "labels": mcp_labels,
        "input_form": {
            "title": "MCP docs secret",
            "instructions": "Enter the MCP bearer token.",
            "fields": [{"part": "DOCS_TOKEN", "label": "Docs token",
                        "instructions": "Paste the token."}],
        },
    }
    secret = "mcp-masked-secret-7172"
    model = parked_model(mcp_form)
    runtime = parking({"setup": model})
    notified = []
    if mcp_svc := runtime.services.get("mcp_servers"):
        if mcp_svc.door is not None:
            orig = mcp_svc.door.credentials_changed

            def track(name):
                notified.append(name)
                return orig(name)

            mcp_svc.door.credentials_changed = track
    try:
        sid, ask = park(runtime, mode="readOnly")
        assert ask["kind"] == "secret"
        assert ask["about"] == f"MCP server docs at {mcp_url}"
        server = Server(runtime, runtime.paths)
        from core import attribution
        from server.services import Principal

        user = Principal(actor=attribution.DEFAULT_USER_ACTOR)
        # Reject CR/LF in MCP secret value.
        with pytest.raises(Refused, match="single line"):
            runtime.services["credentials"].answer({
                "session": sid, "ask": ask["id"],
                "values": {"DOCS_TOKEN": "bad\nvalue"},
            }, principal=user)
        reply = server.reply_to("credentials/answer", {
            "message": "credentials/answer", "id": "mcp-answer",
            "session": sid, "ask": ask["id"], "source": "cli",
            "values": {"DOCS_TOKEN": secret},
        }, version.PROTOCOL)
        assert reply == {"ok": True, "saved": True}
        go(runtime)
        assert CustodyStore().get_secret("mcp:docs") == {"DOCS_TOKEN": secret}
        assert secret not in repr(model.calls)
        assert "docs" in notified

        # Delete MCP secret requires approval and notifies mcp_servers.
        del_runtime = parking({"setup": parked_model({"action": "delete", "ref_id": "mcp:docs"})})
        try:
            del_sid, del_ask = park(del_runtime)
            assert del_ask["kind"] == "permission" and "mcp:docs" in del_ask["about"]
            send(del_runtime, "yes", session=del_sid, reply_to=del_ask["id"], choice="yes")
            go(del_runtime)
            assert CustodyStore().get_secret("mcp:docs") is None
        finally:
            del_runtime.stop()
    finally:
        runtime.stop()


def test_mcp_oauth_catalog_inference_ready_and_delete_refusal(tmp_path):
    from custody import AuthKernel, AuthProvider

    provider = AuthProvider(
        provider_id="mcp_docs",
        title="docs",
        flow="pkce_loopback",
        issuer="https://auth.example.test",
        resource="https://docs.example.test/mcp",
        discovery_url="https://auth.example.test/.well-known/oauth-authorization-server",
        scopes=(),
        client_registration="static",
        client_id="mcp-client",
        identity_mode="resource",
        target_noun="MCP server",
    )
    store = CustodyStore(tmp_path / "custody")
    kernel = AuthKernel(provider, store=store, owner="mcp", target="docs")
    identifier = install_account(kernel, bearer="mcp-bearer", refresh=None)
    ref = account_entry(kernel, identifier)["ref_id"]
    catalog = catalog_for(store)
    row = catalog.get_entry(ref)
    assert row["owner"] == "mcp" and row["inference_ready"] is True

    call = SimpleNamespace(name="credentials", args={"action": "delete", "ref_id": ref}, notes={})
    denied = CredentialInput(store, lambda *a, **kw: None).approve(call)
    assert "zero mcp logout docs" in denied.reason
    with pytest.raises(CustodyError, match="zero mcp logout docs"):
        delete_approved(catalog, ref, {"ref_id": ref, **expected_entry(account_entry(kernel, identifier))})
