"""Fetch from the web over a mocked transport."""

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx2
import pytest

from core import tools
from core.control import Stopped
from components.permissions.asks import Asks
from components.web import tool as web
from components.sandbox.sandbox import Sandbox

LIMITS = {"web_timeout": 30}
PUBLIC = "93.184.215.14"


class Call:
    def __init__(self, name, **args):
        self.name, self.args = name, args
        self.arguments = json.dumps(args)
        self.notes = {}


def access(handler=None):
    return web.Web(transport=httpx2.MockTransport(handler) if handler else None)


def page(body, status=200, kind="text/html; charset=utf-8", headers=None):
    def handler(request):
        content = body.encode() if isinstance(body, str) else body
        headers_ = {"content-type": kind, **(headers or {})}
        return httpx2.Response(status, headers=headers_, content=content)

    return handler


def fetch(url, net, box=None, **options):
    """A fetch; `box` is the session's, which the fetch never runs in."""
    return web.fetch_url(url, limits=LIMITS, web=net, **options)


@pytest.fixture
def box(tmp_path):
    return Sandbox(tmp_path / "workspace")


# fetch_url: what comes back

HTML = """<html><head><title>Example page</title><style>p {color: red}</style>
<script>alert("hi")</script></head><body><h1>Hello</h1>
<p>Some <a href="https://example.org/more">text</a>.</p><noscript>enable js</noscript>
<ul><li>one</li><li>two</li></ul></body></html>"""


def test_html_comes_back_as_markdown_under_a_fact_line(box):
    text = fetch("https://example.org/", access(page(HTML)), box)
    head, _, body = text.partition("\n\n")
    assert head == (
        'Fetched https://example.org/ (HTTP 200, text/html): "Example page", '
        f"{len(body)} characters as Markdown. The text is the page's own."
    )
    assert "# Hello" in body
    assert "[text](https://example.org/more)" in body
    assert "- one" in body
    for gone in ("alert", "color: red", "enable js", "Example page"):
        assert gone not in body


def test_text_and_json_pass_as_they_are(box):
    plain = access(page("plain *text*", kind="text/plain"))
    text = fetch("https://example.org/a.txt", plain, box)
    assert text.endswith("\n\nplain *text*")
    assert "(HTTP 200, text/plain): 12 characters." in text
    data = fetch("https://example.org/a.json",
                 access(page('{"a": 1}', kind="application/json")), box)
    assert data.endswith('\n\n{"a": 1}')


def test_a_declared_charset_is_used(box):
    body = "<html><body><p>中文</p></body></html>".encode("gbk")
    net = access(page(body, kind="text/html; charset=gbk"))
    text = fetch("https://example.org/", net, box)
    assert "中文" in text


def test_a_type_that_isnt_text_is_refused(box):
    text = fetch("https://example.org/a.pdf",
                 access(page(b"%PDF-1.7" + b"\0" * 2000, kind="application/pdf")), box)
    assert text == "Not fetched: application/pdf (2,008 bytes) isn't text."


def test_a_long_page_comes_back_whole(box):
    # Its share of the context's room is the context component's to judge
    # (context/test_context.py)
    words = " ".join(f"word{i}" for i in range(10_000))
    text = fetch("https://example.org/docs/big-page.html",
                 access(page(f"<html><body><p>{words}</p></body></html>")), box)
    head, _, body = text.partition("\n\n")
    assert body == words
    assert head.endswith(f"{len(words):,} characters as Markdown. The text is "
                         "the page's own.")


def test_the_request_names_zero(box):
    seen = {}

    def handler(request):
        seen.update(request.headers)
        return httpx2.Response(200, headers={"content-type": "text/plain"},
                               content=b"ok")

    fetch("https://example.org/", access(handler), box)
    assert "ZERO" in seen["user-agent"] and "Chrome" not in seen["user-agent"]
    assert "text/markdown" in seen["accept"] and "text/html" in seen["accept"]


def test_a_body_past_the_byte_cap_is_cut(box):
    net = access(page("a" * 1_500_000, kind="text/plain"))
    text = web.fetch_url("https://example.org/", web=net,
                         limits={**LIMITS, "web_fetch_max_megabytes": 1})
    assert "only its first 1,048,576 bytes were read" in text


# fetch_url: refusals and failures


def test_a_refused_fetch_shows_the_start_of_the_page_and_where_else_to_look(box):
    wall = "<html><body><p>You've been blocked by network security.</p></body></html>"
    text = fetch("https://www.reddit.com/r/x/", access(page(wall, status=403)), box)
    assert text.startswith("Not fetched: HTTP 403 from www.reddit.com (")
    assert "You've been blocked by network security." in text
    assert text.endswith(
        "Some sites refuse plain fetches; a skill or an MCP server may reach them."
    )


def test_a_missing_page_has_no_such_line(box):
    text = fetch("https://example.org/gone", access(page("no such page", status=404,
                                                        kind="text/plain")), box)
    assert text == (
        'Not fetched: HTTP 404 from example.org (12 characters: "no such page").'
    )


def test_redirects_are_followed_and_named(box):
    def handler(request):
        if request.url.path == "/old":
            return httpx2.Response(301, headers={"location": "/new"})
        return httpx2.Response(200, headers={"content-type": "text/plain"},
                               content=b"here")

    text = fetch("https://example.org/old", access(handler), box)
    assert text.startswith("Fetched https://example.org/new (redirected from "
                           "https://example.org/old; HTTP 200, text/plain)")


def test_too_many_redirects_stop(box):
    def handler(request):
        n = int(request.url.path.strip("/") or 0)
        return httpx2.Response(302, headers={"location": f"/{n + 1}"})

    text = fetch("https://example.org/0", access(handler), box)
    assert text == (
        "Not fetched: more than 5 redirects, the last to https://example.org/6."
    )


def test_redirects_can_reach_local_addresses_without_resolving_in_the_tool(box):
    seen = []

    def handler(request):
        seen.append(str(request.url))
        if len(seen) == 1:
            return httpx2.Response(302, headers={"location": "http://192.168.1.1/admin"})
        return page("LAN page")(request)

    text = fetch("https://example.org/", access(handler), box)
    assert "LAN page" in text and "http://192.168.1.1/admin" in text
    assert seen == ["https://example.org/", "http://192.168.1.1/admin"]


def test_a_timeout_is_said(box):
    def handler(request):
        raise httpx2.ReadTimeout("slow", request=request)

    text = fetch("https://example.org/", access(handler), box)
    assert text == "Not fetched: example.org gave no answer within 30 s."


def test_a_name_that_doesnt_resolve(box):
    def handler(request):
        raise httpx2.ConnectError("Name or service not known", request=request)

    text = fetch("https://nowhere.invalid/", access(handler), box)
    assert "nowhere.invalid couldn't be reached" in text and "Name or service not known" in text


@pytest.mark.parametrize("url", ["ftp://example.org/a", "file:///etc/passwd",
                                 "example.org", "https://user:pw@example.org/"])
def test_only_plain_http_urls(url, box):
    text = fetch(url, access(page("x")), box)
    assert text.startswith("Not fetched: ")
    assert "http" in text


def test_a_stop_returns_at_once(box):
    release = threading.Event()

    def handler(request):
        release.wait(5)
        return httpx2.Response(200, content=b"late")

    stop = threading.Event()
    threading.Timer(0.2, stop.set).start()
    started = time.monotonic()
    with pytest.raises(Stopped):
        fetch("https://example.org/", access(handler), box, stop=stop)
    assert time.monotonic() - started < 2
    release.set()


# fetch_url: the address


@pytest.mark.parametrize("url", [
    "http://127.0.0.1:8080/", "http://localhost/", "http://router.lan/", "http://[::1]/",
    "http://10.0.0.5/", "http://100.64.1.2/", "http://169.254.169.254/latest/",
    "http://198.18.0.5/", "http://mixed.example/", "http://mapped.example/",
])
def test_addresses_use_the_same_binary_network_rule(url, box):
    seen = []
    net = access(lambda request: seen.append(str(request.url)) or page("reached")(request))
    refused = fetch(url, net, box, network="off")
    assert refused.failed and refused.text == web.NETWORK_OFF and seen == []
    assert "reached" in fetch(url, net, box, network="on")
    assert seen == [url]
    call = Call("fetch_url", url=url)
    assert Asks(tool_context={"network": "on"}).before_tool(call) is None
    assert "rule" not in call.notes


@pytest.fixture
def local_http(monkeypatch):
    monkeypatch.setenv("no_proxy", "*")
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append((self.path, self.headers["Host"]))
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(b"fixture")

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True,
        )
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", requests
        finally:
            server.shutdown()
            thread.join(1)


def test_on_reaches_a_local_server_and_off_never_connects(local_http):
    local, requests = local_http
    net = web.Web(None)
    assert fetch(f"{local}/blocked", net, network="off").failed
    assert requests == []
    result = fetch(f"{local}/direct", net, network="on")
    assert "(HTTP 200, text/plain)" in result and "fixture" in result
    assert requests == [("/direct", local.removeprefix("http://"))]


def test_a_public_fetch_and_a_search_ask_nothing(tmp_path):
    calls = (Call("fetch_url", url="https://example.org/"),
             Call("search_web", query="q"))
    for call in calls:
        assert Asks().before_tool(call) is None
        assert "rule" not in call.notes


def test_the_cli_shows_a_fetchs_url_and_a_searchs_query():
    # A call's line is its tool's summary, which the server sends
    from client.render import call_line
    from core import entries
    from server import replies

    def line(name, **args):
        call = entries.make(
            "tool_call", id="c",
            fields={"name": name, "arguments": json.dumps(args)},
        )
        entry = entries.make("assistant_reply", origin="model", entries=(call,))
        summaries = replies.call_summaries(entry)
        return call_line(call.to_dict(), summaries)

    assert line("fetch_url", url="https://example.org/") == (
        "fetch_url https://example.org/")
    assert line("search_web", query="linux kernel", count=3) == (
        'search_web "linux kernel"')
    assert line("run_command", command="ls") == "$ ls"


# From a live probe


def test_links_come_back_whole_and_images_as_their_words(box):
    html = ('<html><body><a href="/login">Sign in</a> <a href="docs/a.html">A</a> '
            '<img src="/logo.svg" alt="Logo"><img src="/x.png"></body></html>')
    text = fetch("https://example.org/start/", access(page(html)), box)
    assert "[Sign in](https://example.org/login)" in text
    assert "[A](https://example.org/start/docs/a.html)" in text
    assert "Logo" in text and "logo.svg" not in text and "x.png" not in text


def test_a_page_with_no_text_outside_its_scripts_says_so(box):
    html = "<html><head><title>Reddit</title><script>app()</script></head><body></body>"
    text = fetch("https://www.reddit.com/r/kde/", access(page(html)), box)
    assert text == (
        'Fetched https://www.reddit.com/r/kde/ (HTTP 200, text/html): "Reddit", 0 '
        "characters as Markdown. Its HTML holds no text outside its scripts. Some "
        "sites refuse plain fetches; a skill or an MCP server may reach them."
    )


def test_both_tools_say_they_reach_the_network_the_sandbox_doesnt():
    """With only the sandbox's "there is no network", the model wondered
    whether the web tools could work."""
    told = {t["function"]["name"]: t["function"]["description"]
            for t in tools.schemas(LIMITS, {"web": access()})}
    assert "Uses the host's network" in told["search_web"]
    assert "Fetches run through ZERO's server" in told["fetch_url"]


@pytest.mark.parametrize("mode", ["readOnly", "workspace", "full"])
@pytest.mark.parametrize("network", ["off", "on"])
def test_session_web_access(scripted, monkeypatch, mode, network):
    from components.model.apis.search import SearchResponse, Source
    from components.web.search import SearchService
    from helpers import tool_results

    requests, asks, search_lookups = [], [], []

    def handler(request):
        requests.append(request.headers["Host"])
        if request.url.path == "/redirect":
            return httpx2.Response(302, headers={"location": "https://public.test/page"})
        return page("Web fixture")(request)

    class Search:
        MAX_RESULTS = 10

        def search(self, service, query, count, seconds, transport, check):
            search_lookups.append(query)
            return SearchResponse([Source("https://example.org/page", title="Search fixture")])

    service = SearchService("sample", "Sample", "https://search.test", Search())

    monkeypatch.setattr(web, "available_services", lambda: {service.name: service})
    session, model = scripted([
        {"tools": [("search_web", {"query": "fixture"})]},
        {"tools": [("fetch_url", {"url": "https://example.org/redirect"})]},
        {"tools": [("fetch_url", {"url": "http://127.0.0.1/"})]},
        {"tools": [("fetch_url", {"url": "http://router.lan/"})]},
        {"content": "The model route still works."},
    ], mode=mode, network=network, ask=lambda call, why: asks.append(why) or True)
    session.tool_context["web"] = access(handler)
    advertised = {tool["function"]["name"] for tool in session.tool_schemas()}
    assert ("search_web" in advertised) is (network == "on")
    assert ("fetch_url" in advertised) is (network == "on")
    session.run_turn("Check each web path.")
    results = tool_results(session)
    assert model.done and len(model.calls) == 5
    if network == "off":
        assert requests == asks == search_lookups == []
        assert results == ["Network is off in this session."] * 4
        return
    assert search_lookups == ["fixture"] and "Search fixture" in results[0]
    assert requests == ["example.org", "public.test", "127.0.0.1", "router.lan"]
    assert not asks
    assert len(results) == 4
    for result, host in zip(results[1:], requests[1:], strict=True):
        assert "Web fixture" in result
        assert host in result
        assert "permission" not in result
