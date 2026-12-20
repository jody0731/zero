"""Search routing, Auto, and Google search through real adapters."""

import json

import httpx2
import pytest
from credential_fixtures import seed_model_key

import assembly
import paths as home_paths
from custody import CustodyStore
import settings
from first_party import discover
from components.model import servers
from components.web import manifest as web_manifest
from components.web import tool as web_tool
from components.web.tool import Web, search_web
from core import entries, tools

QUERY = "Python pathlib documentation"
SOURCE = "https://docs.python.org/3/library/pathlib.html"
OPENAI = "https://api.openai.com/v1/responses"
DEEPSEEK = "https://api.deepseek.com/v1/tools/search"
GOOGLE = "https://generativelanguage.googleapis.com/v1beta/interactions"
KIMI = "https://api.moonshot.cn/v1/tools/search"
TAVILY = "https://api.tavily.com/search"
KEYS = {
    "deepseek": "test-key-only-for-direct-search",
    "google": "test-key-only-for-google-search",
    "openai": "test-key-only-for-responses-search",
    "kimi": "test-key-only-for-search-basic",
}


@pytest.fixture
def credentials(paths, monkeypatch):
    for name in (
        "DEEPSEEK_API_KEY", "GEMINI_API_KEY", "OPENAI_API_KEY", "MOONSHOT_API_KEY",
    ):
        monkeypatch.delenv(name, raising=False)

    def connect(*names):
        for name in KEYS.keys() - set(names):
            if servers.credential_ref(name) in CustodyStore().entries():
                CustodyStore().delete(servers.credential_ref(name))
        for name in names:
            seed_model_key(name, KEYS[name])

    return connect


def results():
    return [{"url": SOURCE, "title": "Pathlib", "content": "Object-oriented paths."}]


def streamed_search():
    events = [
        ("response.output_text.delta", {
            "item_id": "m", "output_index": 1, "content_index": 0,
            "delta": "Pathlib implements filesystem paths.", "logprobs": [],
        }),
        ("response.completed", {"response": {
            "id": "r", "object": "response", "created_at": 0,
            "model": "prism-small", "status": "completed",
            "parallel_tool_calls": False, "tool_choice": "required", "tools": [],
            "output": [
                {"type": "web_search_call", "id": "w", "status": "completed",
                 "action": {"type": "search", "query": QUERY, "sources": [
                     {"type": "url", "url": "https://www.python.org/"},
                 ]}},
                {"type": "message", "id": "m", "status": "completed",
                 "role": "assistant", "content": [
                     {"type": "output_text",
                      "text": "Pathlib implements filesystem paths.",
                      "annotations": [{"type": "url_citation", "url": SOURCE,
                                       "title": "Pathlib", "start_index": 0,
                                       "end_index": 7}]}]},
            ],
        }}),
    ]
    data = "".join(
        f"event: {kind}\ndata: "
        + json.dumps({"type": kind, "sequence_number": index, **fields})
        + "\n\n"
        for index, (kind, fields) in enumerate(events)
    )
    return httpx2.Response(200, headers={"Content-Type": "text/event-stream"},
                           content=data.encode())


def google_search_reply():
    return httpx2.Response(200, json={
        "id": "int-1",
        "status": "completed",
        "outputs": [
            {
                "type": "google_search_call",
                "id": "gs-1",
                "arguments": {"queries": ["python pathlib docs"]},
            },
            {
                "type": "google_search_result",
                "call_id": "gs-1",
                "result": [
                    {
                        "url": SOURCE,
                        "title": "pathlib",
                        "snippet": "Object-oriented filesystem paths.",
                    },
                ],
            },
            {
                "type": "text",
                "text": "Pathlib models filesystem paths as objects.",
                "annotations": [
                    {
                        "type": "url_citation",
                        "url": SOURCE,
                        "title": "pathlib",
                        "start_index": 0,
                        "end_index": 43,
                    },
                ],
            },
        ],
        "grounding_metadata": {
            "web_search_queries": ["python pathlib docs", "pathlib stdlib"],
            "search_entry_point": {
                "rendered_content": (
                    "<div><a href='https://google.com'>Search</a></div>"
                ),
            },
            "grounding_chunks": [
                {"web": {"uri": "https://www.python.org/", "title": "Python.org"}},
            ],
            "grounding_supports": [
                {
                    "segment": {
                        "start_index": 0,
                        "end_index": 7,
                        "text": "Pathlib",
                    },
                    "grounding_chunk_indices": [0],
                },
            ],
        },
    })


class SearchTransport:
    def __init__(self, status=None, google_reply=None):
        self.status = status or {}
        self.google_reply = google_reply
        self.seen = []

    def web(self, model_server=None):
        return Web(transport=httpx2.MockTransport(self.request),
                   model_server=model_server)

    def request(self, request):
        url = str(request.url)
        auth = request.headers.get("Authorization") or request.headers.get(
            "x-goog-api-key",
        )
        self.seen.append((url, auth, json.loads(request.content)))
        if url in self.status:
            status = self.status[url]
            if status is None:
                raise httpx2.ReadTimeout("provider timeout")
            return httpx2.Response(
                status, headers={"Location": "https://unrelated.example/"},
                json={"error": {"message": f"Echoed {KEYS['openai']}"}},
            )
        if url == OPENAI:
            return streamed_search()
        if url == GOOGLE:
            return (
                self.google_reply() if callable(self.google_reply)
                else google_search_reply()
            )
        if url == DEEPSEEK:
            return httpx2.Response(200, json={"results": [
                {**results()[0], "date": "2026-11-19T00:00:00Z",
                 "site_name": "Python".encode().hex(), "summary": "Provider text"},
            ]})
        field = "search_results" if url == KIMI else "results"
        return httpx2.Response(200, json={field: results()})


def search_script(service=None):
    args = {"query": QUERY, "count": 2}
    if service:
        args["service"] = service
    return {"tools": [("search_web", args)]}


@pytest.mark.parametrize("other_keys", [(), ("deepseek",)])
def test_responses_lookup_is_isolated_and_keeps_citations(
    credentials, scripted, other_keys,
):
    credentials("openai", *other_keys)
    transport = SearchTransport()
    session, brain = scripted([search_script(), {"content": "Finished."}])
    session.tool_context["web"] = transport.web("openai")
    session.run_turn("Original user text. Private conversation fixture.")

    [(url, key, body)] = transport.seen
    assert (url, key) == (OPENAI, f"Bearer {KEYS['openai']}")
    assert json.loads(body["input"]) == {"query": QUERY, "count": 2}
    assert "messages" not in body and "ori_question" not in body
    assert "Private conversation" not in json.dumps(body)
    assert body["max_tool_calls"] == 1 and body["store"] is False
    record, = [r for r in session.log.branch() if entries.has(r.entry, "tool_result")]
    assert record.entry.get("fields") == {
        "service": "openai", "source_urls": (SOURCE, "https://www.python.org/"),
    }
    assert "Summary written by OpenAI" in record.entry.get("result")
    assert SOURCE in brain.calls[-1][-1]["content"]


@pytest.mark.parametrize("service,url,body", [
    ("deepseek", DEEPSEEK, {"query": QUERY, "count": 3}),
    ("kimi", KIMI, {"text_query": QUERY, "limit": 3}),
])
def test_direct_apis_receive_only_task_query_and_count(credentials, service, url, body):
    credentials("deepseek", "openai", "kimi")
    transport = SearchTransport()
    result = search_web(
        QUERY, 3, web=transport.web(service), limits={"search_service": service},
    )
    assert not result.failed
    assert result.fields == {"service": service, "source_urls": (SOURCE,)}
    assert transport.seen == [(url, f"Bearer {KEYS[service]}", body)]
    if service == "deepseek":
        assert "2026-11-19 · Python" in result.text
        assert "Provider summary\n   Provider text" in result.text


def test_google_native_search_preserves_citations_and_suggestions(
    credentials, scripted,
):
    credentials("google", "openai")
    transport = SearchTransport()
    session, brain = scripted([search_script(), {"content": "Done."}])
    session.tool_context["web"] = transport.web("google")
    session.run_turn("Look up pathlib. Private session text.")

    [(url, key, body)] = transport.seen
    assert url == GOOGLE
    assert key == KEYS["google"]
    assert body["tools"] == [{"type": "google_search"}]
    assert body["store"] is False
    assert json.loads(body["input"]) == {"query": QUERY, "count": 2}
    assert "Private session text" not in json.dumps(body)

    record, = [r for r in session.log.branch() if entries.has(r.entry, "tool_result")]
    fields = record.entry.get("fields")
    assert fields["service"] == "google"
    assert fields["source_urls"] == (SOURCE, "https://www.python.org/")
    assert fields["web_search_queries"] == ("python pathlib docs", "pathlib stdlib")
    assert "rendered" not in fields["search_suggestions_html"]
    assert "https://google.com" in fields["search_suggestions_html"]
    assert len(fields["citations"]) == 2
    assert fields["citations"][0]["urls"] == (SOURCE,)
    assert fields["citations"][1]["text"] == "Pathlib"
    assert fields["citations"][1]["urls"] == ("https://www.python.org/",)
    assert "Summary written by Google Gemini" in record.entry.get("result")
    assert "Search queries: python pathlib docs, pathlib stdlib" in (
        record.entry.get("result")
    )
    assert SOURCE in brain.calls[-1][-1]["content"]


def test_google_search_preserves_camel_case_grounding(credentials):
    credentials("google")
    secret = KEYS["google"]

    def camel_reply():
        return httpx2.Response(200, json={
            "candidates": [{
                "content": {"parts": [{"text": f"Summary echoing {secret}."}]},
                "groundingMetadata": {
                    "webSearchQueries": ["pathlib docs", f"leak {secret}"],
                    "searchEntryPoint": {
                        "renderedContent": f"<div>{secret}</div>",
                    },
                    "groundingChunks": [
                        {"web": {"uri": SOURCE, "title": "Pathlib"}},
                        {"web": {"uri": f"https://bad.example/{secret}", "title": "X"}},
                    ],
                    "groundingSupports": [
                        {
                            "segment": {
                                "startIndex": 0, "endIndex": 7, "text": "Summary",
                            },
                            "groundingChunkIndices": [0, 1],
                        },
                    ],
                },
            }],
        })

    transport = SearchTransport(google_reply=camel_reply)
    result = search_web(QUERY, 2, web=transport.web("google"))
    assert not result.failed
    assert secret in result.text
    urls = (SOURCE, f"https://bad.example/{secret}")
    assert result.fields["source_urls"] == urls
    assert result.fields["citations"] == (
        {"text": "Summary", "urls": urls, "start_index": 0, "end_index": 7},
    )
    assert result.fields["web_search_queries"] == ("pathlib docs", f"leak {secret}")
    assert result.fields["search_suggestions_html"] == f"<div>{secret}</div>"


def test_google_search_parses_live_interactions_steps_shape(credentials):
    """Regression fixture from live /v1beta/interactions google_search response."""
    credentials("google")

    def live_shape_reply():
        return httpx2.Response(200, json={
            "status": "completed",
            "steps": [
                {
                    "id": "call_1",
                    "type": "google_search_call",
                    "arguments": {"queries": ["python 3.14 free threaded"]},
                    "search_type": "web_search",
                },
                {
                    "call_id": "call_1",
                    "type": "google_search_result",
                    "result": [{
                        "search_suggestions": (
                            "<div class=\"container\"><a href=\"https://www.google.com"
                            "/search?q=python\">Python 3.14</a></div>"
                        ),
                    }],
                },
                {
                    "type": "model_output",
                    "content": [{
                        "type": "text",
                        "text": "Python 3.14 supports free-threaded builds.",
                        "annotations": [{
                            "type": "url_citation",
                            "start_index": 0,
                            "end_index": 11,
                            "url": SOURCE,
                            "title": "docs.python.org",
                        }],
                    }],
                },
            ],
        })

    transport = SearchTransport(google_reply=live_shape_reply)
    result = search_web(QUERY, 3, web=transport.web("google"))
    assert not result.failed
    assert result.fields["source_urls"] == (SOURCE,)
    assert result.fields["web_search_queries"] == ("python 3.14 free threaded",)
    assert "Python 3.14</a>" in result.fields["search_suggestions_html"]
    assert result.fields["citations"] == ({
        "text": "Python 3.14",
        "urls": (SOURCE,),
        "start_index": 0,
        "end_index": 11,
    },)
    assert "Python 3.14 supports free-threaded builds." in result.text


def test_auto_skips_unconnected_shell_keys_across_servers(credentials, monkeypatch):
    credentials()
    for name in ("kimi", "openai", "deepseek"):
        monkeypatch.setenv(servers.find(name).key_env, KEYS[name])
    discover("openai")
    transport = SearchTransport()
    local_web = transport.web("local")

    # No connected accounts, even though the shell has three keys.
    answer = search_web(QUERY, web=local_web)
    assert not answer.failed
    assert answer.fields["service"] == "tavily"
    assert transport.seen == [
        (TAVILY, None, {"query": QUERY, "max_results": 10}),
    ]

    # Naming another paid server under auto is refused with zero calls.
    refused = search_web(QUERY, service="openai", web=transport.web("deepseek"))
    assert refused.failed
    assert "paid server" in refused.text
    assert len(transport.seen) == 1

    # Naming another paid server from a local model is also refused.
    refused_local = search_web(QUERY, service="kimi", web=local_web)
    assert refused_local.failed
    assert len(transport.seen) == 1


def test_direct_search_billing_marks_only_a_result_bearing_reply(credentials):
    credentials("deepseek")
    network = SearchTransport()
    notes = {}
    answer = search_web(QUERY, web=network.web("deepseek"), notes=notes)
    assert not answer.failed and notes["web"]["billed"]
    empty = Web(transport=httpx2.MockTransport(
        lambda request: httpx2.Response(200, json={"results": []}),
    ), model_server="deepseek")
    assert "No results" in search_web(QUERY, web=empty, notes=notes).text
    assert not notes["web"]["billed"]


@pytest.mark.parametrize("status", [None, 302, 307, 401, 402, 429, 503])
def test_one_failed_request_reports_actual_service_without_redirect_or_retry(
    credentials, status,
):
    credentials("openai")
    transport = SearchTransport({OPENAI: status})
    answer = search_web(QUERY, 2, web=transport.web("openai"))
    assert answer.failed and answer.fields["service"] == "openai"
    assert "openai" in answer.text
    if status == 402:
        assert KEYS["openai"] in answer.text
    assert ("gave no data" if status is None else f"HTTP {status}") in answer.text
    assert [row[0] for row in transport.seen] == [OPENAI]


@pytest.mark.parametrize("service, url", [
    ("openai", OPENAI), ("deepseek", DEEPSEEK), ("google", GOOGLE), ("kimi", KIMI),
])
def test_search_errors_preserve_code_and_message_on_every_keyed_route(
    credentials, service, url,
):
    credentials(service)
    key = KEYS[service]
    seen = []

    def reply(request):
        seen.append(str(request.url))
        return httpx2.Response(
            403, json={"error": {"code": key, "message": f"denied\r\n{key}"}},
            headers={"X-Private-Details": "header-secret"},
        )

    answer = search_web(
        QUERY, web=Web(transport=httpx2.MockTransport(reply), model_server=service),
    )
    assert answer.failed
    assert f"HTTP 403 (Forbidden). {key} · denied {key}" in answer.text
    assert "header-secret" not in answer.text
    assert seen == [url]


@pytest.mark.parametrize(
    "provider, payload, diagnostic",
    [
        ("openai", {"json": {"error": "none available"}}, " none available"),
        ("openai", {"content": b"<html>raw-secret</html>"}, ""),
        ("openai", {"json": "scalar-secret"}, ""),
        ("openai", {}, ""),
        ("deepseek", {"json": [{"code": 509, "message": "upstream busy"}]},
         " 509 · upstream busy"),
        ("deepseek", {"json": {"error": {"code": False, "message": "denied"}}},
         " denied"),
        ("tavily", {"json": {"error": "none available"}}, " none available"),
    ],
)
def test_search_ignores_raw_body_and_headers_and_normalizes_json_details(
    credentials, provider, payload, diagnostic,
):
    if provider != "tavily":
        credentials(provider)
    model_server = "local" if provider == "tavily" else provider
    transport = httpx2.MockTransport(lambda request: httpx2.Response(
        502, headers={"X-Private-Details": "header-secret"}, **payload,
    ))
    answer = search_web(QUERY, web=Web(transport=transport, model_server=model_server))
    assert answer.failed
    assert answer.text.endswith(f"HTTP 502 (Bad Gateway).{diagnostic}")


def test_search_redirect_keeps_its_fixed_text_without_decoding_the_body():
    from components.model.apis.search import SearchError, post_json

    class Redirect(httpx2.Response):
        def json(self):
            pytest.fail("the response body of a redirect is never decoded")

    def handler(request):
        return Redirect(307, headers={"Location": "https://other.example/"})

    with pytest.raises(SearchError) as error:
        post_json(
            DEEPSEEK, {}, {}, 1, httpx2.MockTransport(handler), lambda: None,
        )
    assert str(error.value) == "HTTP 307. The service redirected the lookup."


def test_auto_can_fall_back_to_keyless_on_separate_call(
    credentials, scripted,
):
    credentials("deepseek")
    transport = SearchTransport({DEEPSEEK: 503})
    session, brain = scripted([
        search_script(), search_script("tavily"), {"content": "Finished."},
    ])
    session.tool_context["web"] = transport.web("deepseek")
    session.run_turn("Look up pathlib.")
    assert [row[0] for row in transport.seen] == [DEEPSEEK, TAVILY]
    assert "HTTP 503" in brain.calls[1][-1]["content"]
    assert [r.entry.get("fields")["service"] for r in session.log.branch()
            if entries.has(r.entry, "tool_result")] == ["deepseek", "tavily"]


@pytest.mark.parametrize("key_name", ["search_service", "web_search_service"])
def test_missing_pin_does_not_send_to_another_service(credentials, key_name):
    credentials()
    transport = SearchTransport()
    result = search_web(QUERY, web=transport.web(), limits={key_name: "openai"})
    assert result.failed and "unavailable" in result.text
    assert result.fields["service"] == "openai"
    assert transport.seen == []


def test_a_catalog_capability_does_not_follow_an_overridden_model_url(
    credentials, paths,
):
    credentials("openai")
    with home_paths.models_file().open("a") as config:
        config.write('\n[openai]\nurl = "https://unrelated.example/v1"\n')
    transport = SearchTransport()
    answer = search_web(QUERY, web=transport.web("openai"))
    assert answer.fields["service"] == "tavily"
    assert [row[:2] for row in transport.seen] == [(TAVILY, None)]


@pytest.mark.parametrize("query,count", [
    ("", 1), (" " * 10, 1), ("x" * 129, 1),
    (QUERY, 0), (QUERY, 51), (QUERY, True), (QUERY, "5"),
])
def test_invalid_arguments_never_send(query, count):
    transport = SearchTransport()
    result = search_web(query, count, web=transport.web())
    assert result.failed and transport.seen == []


def test_schema_advertises_auto_choice_and_keyless_services(credentials):
    credentials("openai", "deepseek")
    context = {"web": Web(model_server="local")}
    schema = next(tool["function"] for tool in tools.schemas({}, context)
                  if tool["function"]["name"] == "search_web")
    desc = schema["parameters"]["properties"]["service"]["description"]
    assert "The current choice is deepseek." in desc
    assert "openai" not in desc and "tavily" in desc

    off_schema = next(
        tool["function"] for tool in tools.schemas({"search_service": "off"}, context)
        if tool["function"]["name"] == "search_web"
    )
    assert "off" in off_schema["parameters"]["properties"]["service"]["description"]


def test_search_approval_retired_and_session_setting_is_authoritative(
    credentials, scripted,
):
    assert not hasattr(web_tool, "SearchApproval")
    assert not hasattr(web_manifest, "SearchApproval")

    credentials("deepseek", "openai")
    transport = SearchTransport()
    session, _ = scripted([
        search_script("tavily"), {"content": "Stopped."},
    ], search_service="deepseek")
    session.tool_context["web"] = transport.web("deepseek")
    session.tool_context["web"].bind_session(session)
    # Changing global limits does not override session.settings["search_service"].
    session.tool_context["limits"] = settings.LiveSettings(
        fixed={"search_service": "openai"},
    )
    assert session.run_turn("Try alternate service.") == "answered"
    assert transport.seen == []
    record, = [r for r in session.log.branch() if entries.has(r.entry, "tool_result")]
    assert record.entry.get("failed") is True
    assert "set to 'deepseek'" in record.entry.get("result")

    # Setting search_service = "off" refuses lookups with zero outbound requests.
    session.settings["search_service"] = "off"
    result = search_web(
        QUERY, web=session.tool_context["web"],
        limits=session.tool_context["limits"], web_session=session,
    )
    assert result.failed and "off" in result.text
    assert transport.seen == []


def test_live_session_tracks_switch_fallback_return_and_removed_keys(
    credentials, tmp_path,
):
    from dev.evalkit.scripted import ScriptedModel

    credentials("google", "deepseek")
    discover("google", "deepseek")
    transport = SearchTransport()
    ws = tmp_path / "ws"
    ws.mkdir()
    brain = ScriptedModel([])
    session = assembly.make_session(
        "google/aurora", tmp_path / "sessions",
        client=brain, workspace=ws, mode="full",
        web=transport.web(),
    )
    web = session.tool_context["web"]

    # 1. Active session model is google/aurora -> google search.
    r1 = search_web(QUERY, web=web, limits=session.tool_context["limits"],
                    web_session=session)
    assert not r1.failed and r1.fields["service"] == "google"

    # 2. Temporary fallback_model on deepseek -> live server switches to deepseek.
    fallback = servers.Model("deepseek/swift", client=brain, timeout=5)
    session.model = fallback
    r2 = search_web(QUERY, web=web, limits=session.tool_context["limits"],
                    web_session=session)
    assert not r2.failed and r2.fields["service"] == "deepseek"

    # 3. Return to main_model -> back to google.
    session.model = session.main_model
    r3 = search_web(QUERY, web=web, limits=session.tool_context["limits"],
                    web_session=session)
    assert not r3.failed and r3.fields["service"] == "google"

    # 4. Mid-session model switch to deepseek -> deepseek.
    session.model = fallback
    session.main_model = fallback
    r4 = search_web(QUERY, web=web, limits=session.tool_context["limits"],
                    web_session=session)
    assert not r4.failed and r4.fields["service"] == "deepseek"

    # Removing a credential changes Auto's next selection. The request that
    # selected the original credential is never retried with another one.
    credentials("google")
    r5 = search_web(QUERY, web=web, limits=session.tool_context["limits"],
                    web_session=session)
    assert not r5.failed and r5.fields["service"] == "google"
    assert transport.seen[-1][0] == GOOGLE

    # 6. Explicit session pin to google -> uses google; removing google key -> fails.
    session.settings["search_service"] = "google"
    r6 = search_web(QUERY, web=web, limits=session.tool_context["limits"],
                    web_session=session)
    assert not r6.failed and r6.fields["service"] == "google"

    credentials()
    r7 = search_web(QUERY, web=web, limits=session.tool_context["limits"],
                    web_session=session)
    assert r7.failed and "unavailable" in r7.text


def test_legacy_null_web_search_service_in_log_normalizes_in_runs_with_and_session(
    paths, tmp_path,
):
    """An older log with `web_search_service: null` normalizes to `auto`
    in both `session/read` (`runs_with`, strict schema) and `server_session`."""
    import assembly
    from dev.evalkit.scripted import ScriptedModel
    from server.main import build_runtime
    from server.server import Server
    from sessions.log import Log

    ws = tmp_path / "ws"
    ws.mkdir()
    runtime = build_runtime(paths, model="scripted")
    try:
        sid = "20261124-090000-legacy01"
        runtime.store.add_session(sid, {
            "title": "Legacy",
            "source": "cli",
            "model": "scripted",
            "mode": "workspace",
            "network": "on",
            "workspace": str(ws),
        })
        log = Log(paths.sessions / f"{sid}.jsonl")
        log.append(
            "session",
            model="scripted",
            mode="workspace",
            settings={"web_search_service": None},
        )
        runs = runtime.runs_with(sid)
        assert runs["search_service"] == "auto"

        # Strict Protocol 8 schema validation of session/read reply succeeds.
        srv = Server(runtime, paths)
        reply = srv.answer({"message": "session/read", "session": sid})
        assert reply["ok"] is True
        assert reply["runs_with"]["search_service"] == "auto"
        if srv.reply_check is not None:
            srv.reply_check("session/read", reply, "reply")

        # Restored server_session also resolves None -> auto.
        info = runtime.store.session(sid)
        session = assembly.server_session(
            paths, sid, info, log=log, client=ScriptedModel([]),
        )
        assert session.settings["search_service"] == "auto"
    finally:
        runtime.store.close()


def test_auto_sends_only_to_the_selected_saved_connection_and_never_fails_over(credentials, monkeypatch):
    credentials("deepseek", "openai")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "shell-only")
    transport = SearchTransport()
    result = search_web(QUERY, 3, web=transport.web("local"))
    assert not result.failed and result.fields["service"] == "deepseek"
    assert transport.seen == [(DEEPSEEK, f"Bearer {KEYS['deepseek']}", {"query": QUERY, "count": 3})]
    exhausted = SearchTransport({DEEPSEEK: 429})
    assert search_web(QUERY, web=exhausted.web("local")).failed
    assert [row[0] for row in exhausted.seen] == [DEEPSEEK]
    blocked = search_web(QUERY, service="openai", web=transport.web("local"))
    assert blocked.failed and "paid server" in blocked.text and len(transport.seen) == 1


@pytest.mark.parametrize("capability", ["search", "stt", "tts", "image", "video"])
def test_auto_has_one_route_per_capability_even_after_a_key_changes(capability, credentials, monkeypatch):
    from components.model.apis import select_utility_service
    from components.model.apis.credentials import utility_api_key

    credentials("google")
    monkeypatch.setenv("GEMINI_API_KEY", "unconnected")
    monkeypatch.setenv("OPENAI_API_KEY", "also-unconnected")
    discover("openai")
    found = servers.utility_services(capability)
    chosen, _ = select_utility_service(found, "private", "auto")
    assert chosen.name == "google" and chosen.source == "custody"
    assert utility_api_key(chosen, RuntimeError) == KEYS["google"]
    if capability != "video":
        same, _ = select_utility_service(found, "openai", "auto")
        assert same.name == "openai" and same.source == "environment"
        assert utility_api_key(same, RuntimeError) == "also-unconnected"
    assert select_utility_service(found, "google", "off")[0] is None
    assert select_utility_service(found, "google", "absent")[0] is None
    credentials()
    with pytest.raises(RuntimeError, match="Save an API key"):
        utility_api_key(chosen, RuntimeError)
    fallback, _ = select_utility_service(servers.utility_services(capability), "private", "auto")
    assert fallback is None or fallback.keyless
