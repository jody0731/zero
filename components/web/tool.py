"""Run web searches and fetches through the server's network connection.

What the model reads states facts: the fetch's status, address, type and size,
a page's own text, and where else a refused page may be reached.
"""

import queue
import re
import threading
import time
from urllib.parse import urljoin, urlsplit

import httpx2

from core.control import Stopped
from components.web.prompts import PROMPTS
from core.tools import Result, tool
from components.model import SERVICE_AUTO, SERVICE_OFF
from components.model.apis.search import SearchError
from components.model.servers import ModelServerError
from components.web import SETTINGS
from components.web.search import available_services, eligible_services, select

QUERY_CHARS = 128
DEFAULT_SEARCH_COUNT = 10
# The web's limits where no session's limits say (a call made without a
# session), as the settings declare them: a fetch's size and redirects, a
# search's results
DEFAULT_LIMITS = {s.name: s.default for s in SETTINGS}
# The start of a refused page shown in its refusal
REFUSAL_CHARS = 300
# Statuses a site answers a fetch it refuses with
REFUSING = {401, 403, 429, 503}
ELSEWHERE = "Some sites refuse plain fetches; a skill or an MCP server may reach them."
# ZERO names itself, in the form crawlers use
USER_AGENT = "Mozilla/5.0 (compatible; ZERO; an AI agent fetching for its user)"
ACCEPT = (
    "text/markdown, text/html;q=0.9, application/xhtml+xml;q=0.9, "
    "text/plain;q=0.8, */*;q=0.1"
)
# Parts of a page that are no text a reader sees
NOT_TEXT = ("script", "style", "noscript", "template", "svg", "iframe", "object",
            "embed", "head")
TEXT_TYPES = ("application/json", "application/xml", "application/javascript")
NETWORK_OFF = "Network is off in this session."


def limit(limits, name):
    """One of the web's limits, as the session's limits stand."""
    return (limits or {}).get(name, DEFAULT_LIMITS[name])


class Web:
    """The session's live model server and the web tools' network access."""

    def __init__(self, transport=None, *, model_server=None):
        self.model_server = model_server
        self.transport = transport
        self._session = None

    def bind_session(self, session):
        """Attach the live session so model switches and settings stay current."""
        self._session = session

    def active_model_server(self, session=None):
        """Explicit server pin if given, else live `session.model.server.name`."""
        if self.model_server is not None:
            return self.model_server
        live = session or self._session
        if live is None:
            return None
        model = getattr(live, "model", None)
        server = getattr(model, "server", None)
        return getattr(server, "name", None)


class Refused(Exception):
    """The fetch stops here; the message is what the model reads."""


# web_search


def active_search_setting(limits, web=None, session=None):
    """Authoritative `search_service`: session.settings first, else limits."""
    live = session or (web._session if web is not None else None)
    if live is not None:
        session_settings = getattr(live, "settings", None)
        if isinstance(session_settings, dict):
            for key in ("search_service", "web_search_service"):
                if key in session_settings:
                    value = session_settings[key]
                    return SERVICE_AUTO if value is None else value
    if limits is not None:
        for key in ("search_service", "web_search_service"):
            if key in limits:
                value = limits[key]
                return SERVICE_AUTO if value is None else value
    return SERVICE_AUTO


def web_ready(context):
    return context.get("network") != "off" and context.get("web") is not None


def describe_search_service(limits, context):
    text = PROMPTS.text("service", label="Search")
    web = context.get("web")
    if not web:
        return text
    session = context.get("web_session")
    saved = active_search_setting(limits, web, session)
    if saved == SERVICE_OFF:
        return PROMPTS.text("service_off", label="Search")
    try:
        services = available_services()
    except ModelServerError:
        return text
    model_server = web.active_model_server(session)
    chosen, _ = select(services, model_server, saved)
    allowed = eligible_services(services, model_server, saved)
    if chosen:
        text += " " + PROMPTS.text("current_service", name=chosen.name)
    if allowed:
        text += " " + PROMPTS.text("available_services", names=", ".join(allowed))
    return text


def search_summary(args):
    text = f'web_search "{args.get("query", "")}"'
    service = args.get("service")
    return f"{text} via {service}" if service else text


def search_arguments_error(query, count=None, *, limits=None):
    most = limit(limits, "web_search_max_results")
    if count is not None and (type(count) is not int or not 1 <= count <= most):
        return f"Search count must be a whole number from 1 to {most}."
    if not isinstance(query, str) or not query.strip() or len(query) > QUERY_CHARS:
        return f"Search query must contain 1 to {QUERY_CHARS} characters."
    return None


def search_count(service, count, limits):
    return min(count or DEFAULT_SEARCH_COUNT, service.api.MAX_RESULTS,
               limit(limits, "web_search_max_results"))


@tool(
    PROMPTS,
    injected=('web', 'notes', 'limits', 'stop', 'web_session', 'network'),
    values={
        "service_choice": describe_search_service,
        "maximum": lambda limits, context: limit(limits, "web_search_max_results"),
        "default_count": lambda limits, context: DEFAULT_SEARCH_COUNT,
    },
    summary=search_summary,
    ready=web_ready,
    traits=("side_by_side",),
    metadata={"permissions": {"needs_permission": lambda args: False}},
)
def web_search(
    query: str, count: int = None, service: str = None, web=None, notes=None, limits=None,
    stop=None, web_session=None, network='on',
):
    """Send a lookup to the service selected by the session's search_service."""
    if network == "off":
        return Result(NETWORK_OFF, failed=True)
    error = search_arguments_error(query, count, limits=limits)
    if error:
        return Result(error, failed=True)
    if web is None:
        return Result("Search is unavailable in this session.", failed=True)
    notes = notes if notes is not None else {}
    route = notes.setdefault("web", {})
    saved = active_search_setting(limits, web, web_session)
    model_server = web.active_model_server(web_session)
    try:
        services = available_services()
    except ModelServerError:
        return search_failed(
            service or (None if saved in (SERVICE_AUTO, SERVICE_OFF)
                        else saved),
            "The search service configuration could not be read.",
        )
    chosen, reason = select(services, model_server, saved, service)
    if chosen is None:
        reported_service = (
            service if service is not None
            else (None if saved in (SERVICE_AUTO, SERVICE_OFF) else saved)
        )
        return search_failed(reported_service, reason)
    count = search_count(chosen, count, limits)

    seconds = limit(limits, "web_timeout")
    route.update(search=True, service=chosen.name, billed=None)

    def check():
        if stop is not None and stop.is_set():
            raise Stopped()

    try:
        check()
        answer = run_in_thread(
            lambda: chosen.api.search(chosen, query, count, seconds, web.transport,
                                      check),
            stop, seconds, 0,
        )
    except (SearchError, Refused) as error:
        return search_failed(chosen.name, str(error))
    route["billed"] = answer.billed
    return render_search(chosen, answer)


def search_failed(service, reason):
    message = f"Search with {service} failed. {reason}" if service else reason
    fields = {"service": service, "source_urls": []} if service else {}
    return Result(message, fields=fields, failed=True)


def render_search(service, answer):
    sources = answer.sources
    fields = {"service": service.name, "source_urls": [item.url for item in sources]}
    citations = []
    for span in getattr(answer, "citations", ()) or ():
        urls = list(span.urls)
        if not urls:
            continue
        row = {"text": span.text, "urls": urls}
        if span.start_index is not None:
            row["start_index"] = span.start_index
        if span.end_index is not None:
            row["end_index"] = span.end_index
        citations.append(row)
    if citations:
        fields["citations"] = citations
    suggestions = getattr(answer, "suggestions", None)
    queries = []
    if suggestions is not None:
        queries = [
            q for q in suggestions.web_search_queries
            if isinstance(q, str) and q.strip()
        ]
        if queries:
            fields["web_search_queries"] = queries
        if suggestions.rendered_content:
            fields["search_suggestions_html"] = suggestions.rendered_content
    if not sources:
        if answer.summary:
            lines = [
                f"Summary written by {service.title}",
                "",
                answer.summary,
            ]
            if queries:
                lines.extend(("", f"Search queries: {', '.join(queries)}"))
            return Result("\n".join(lines), fields=fields)
        return Result(f"No results from {service.label}.", fields=fields)
    lines = [f"{len(sources)} results from {service.label}."]
    if answer.summary:
        lines.extend(("", f"Summary written by {service.title}", "", answer.summary))
    for index, source in enumerate(sources, 1):
        lines.extend(("", f"{index}. {source.title or source.url}", f"   {source.url}"))
        where = " · ".join(value for value in (source.date, source.site) if value)
        if where:
            lines.append(f"   {where}")
        if source.summary:
            lines.extend(("   Provider summary",
                          f"   {' '.join(source.summary.split())}"))
        elif source.snippet:
            lines.append(f"   {' '.join(source.snippet.split())}")
    if queries:
        lines.extend(("", f"Search queries: {', '.join(queries)}"))
    return Result("\n".join(lines), fields=fields)


# web_fetch


def fetch_summary(args):
    return f"web_fetch {args.get('url', '')}"


@tool(
    PROMPTS,
    injected=('limits', 'web', 'stop', 'network'),
    ready=web_ready,
    summary=fetch_summary,
    traits=("side_by_side",),
)
def web_fetch(url: str, limits=None, web=None, stop=None, network='on'):
    if network == "off":
        return Result(NETWORK_OFF, failed=True)
    limits = limits or {}
    web = web or Web()
    seconds = limits.get("web_timeout")
    most_bytes = limit(limits, "web_fetch_max_megabytes") << 20
    redirects = limit(limits, "web_fetch_max_redirects")
    try:
        fetched = run_in_thread(
            lambda: get(web, url, seconds, most_bytes, redirects),
            stop, seconds, redirects)
    except Refused as e:
        return f"Not fetched: {e}"
    return render(fetched)


def run_in_thread(work, stop, seconds, redirects):
    """Run `work` in a helper thread; a stop returns at once (Stopped), its
    late result dropped. `seconds` a hop, `redirects` hops after the first,
    set its backstop."""
    done = queue.Queue()

    def run():
        try:
            done.put((True, work()))
        except BaseException as e:
            done.put((False, e))

    threading.Thread(target=run, daemon=True).start()
    # The fetch's own timeout fires first, at each hop; this is a backstop
    deadline = None
    if seconds is not None:
        deadline = time.monotonic() + seconds * (redirects + 1) + 5
    while True:
        if stop is not None and stop.is_set():
            raise Stopped()
        try:
            ok, value = done.get(timeout=0.1)
        except queue.Empty:
            if deadline is not None and time.monotonic() > deadline:
                raise Refused("no answer in time.") from None
            continue
        if ok:
            return value
        raise value


def get(web, url, seconds, most_bytes, redirects):
    """Stream one response, applying the URL and redirect limits at each hop."""
    first = url
    with httpx2.Client(transport=web.transport, timeout=seconds, follow_redirects=False,
                       headers={"user-agent": USER_AGENT, "accept": ACCEPT}) as client:
        for hop in range(redirects + 1):
            host = check_url(url).hostname
            try:
                with client.stream("GET", url) as response:
                    if response.is_redirect and response.headers.get("location"):
                        if hop == redirects:
                            target = urljoin(url, response.headers["location"])
                            raise Refused(
                                f"more than {redirects} redirects, the last to "
                                f"{target}."
                            )
                        url = urljoin(url, response.headers["location"])
                        continue
                    body, cut = read_capped(response, most_bytes)
                    return {
                        "url": url, "first": first, "status": response.status_code,
                        "type": response.headers.get("content-type", ""),
                        "charset": response.charset_encoding, "body": body,
                        "cut": cut, "most_bytes": most_bytes, "host": host,
                    }
            except httpx2.TimeoutException:
                raise Refused(f"{host} gave no answer within {seconds:g} s.") from None
            except httpx2.HTTPError as e:
                raise Refused(f"{host} couldn't be reached ({e}).") from None
    raise AssertionError("unreachable")


def check_url(url):
    if not isinstance(url, str):
        raise Refused("the URL is a string, http:// or https://.")
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        raise Refused("the URL must have a valid host and port.") from None
    if parts.scheme not in ("http", "https") or not parts.hostname or port == 0:
        raise Refused(f"{url} isn't an http:// or https:// URL.")
    if parts.username is not None or parts.password is not None:
        raise Refused("a URL with a user or password in it isn't fetched over http.")
    return parts


def read_capped(response, most_bytes):
    """The body, `most_bytes` at most, and whether it was cut there."""
    chunks, size = [], 0
    for chunk in response.iter_bytes():
        chunks.append(chunk)
        size += len(chunk)
        if size > most_bytes:
            return b"".join(chunks)[:most_bytes], True
    return b"".join(chunks), False


# What the model reads


def render(fetched):
    mime = fetched["type"].split(";")[0].strip().lower()
    body = fetched["body"]
    kind = text_kind(mime, body)
    status = fetched["status"]
    if kind is None and 200 <= status < 300:
        what = mime or "a file of no stated type"
        return f"Not fetched: {what} ({len(body):,} bytes) isn't text."
    title, text = to_text(kind or "text", body, fetched["charset"], fetched["url"])
    if not 200 <= status < 300:
        start = " ".join(text.split())
        shown = start[:REFUSAL_CHARS] + ("…" if len(start) > REFUSAL_CHARS else "")
        line = (f"Not fetched: HTTP {status} from {fetched['host']} "
                f'({len(start):,} characters: "{shown}").')
        if status in REFUSING:
            line += f" {ELSEWHERE}"
        return line
    where = fetched["url"]
    if fetched["first"] != where:
        how = f"redirected from {fetched['first']}; HTTP {status}"
    else:
        how = f"HTTP {status}"
    named = f'"{title}", ' if title else ""
    markdown = " as Markdown" if kind == "html" else ""
    head = f"Fetched {where} ({how}, {mime or 'no stated type'}): {named}"
    head += f"{len(text):,} characters{markdown}."
    if kind == "html" and not text:
        # A page its scripts build: a browser runs them, a fetch doesn't
        head += f" Its HTML holds no text outside its scripts. {ELSEWHERE}"
        return head
    if fetched["cut"]:
        head += (f" The file is longer: only its first {fetched['most_bytes']:,} "
                 "bytes were read.")
    head += " The text is the page's own."
    return f"{head}\n\n{text}"


def text_kind(mime, body):
    """"html", "text", or None for a type that isn't text."""
    if mime in ("text/html", "application/xhtml+xml"):
        return "html"
    if mime.startswith("text/") or mime in TEXT_TYPES:
        return "text"
    if mime.endswith(("+json", "+xml")):
        return "text"
    if not mime and b"\0" not in body[:8192]:
        return "html" if b"<html" in body[:2048].lower() else "text"
    return None


def to_text(kind, body, charset, url):
    """(title, text) of a body: HTML as Markdown, its links made whole from
    `url`, its images their words; the rest decoded."""
    if kind != "html":
        return "", body.decode(charset or "utf-8", errors="replace")
    from bs4 import BeautifulSoup
    from markdownify import MarkdownConverter

    soup = BeautifulSoup(body, "html.parser", from_encoding=charset)
    title = soup.title.get_text(" ", strip=True) if soup.title else ""
    for tag in soup(NOT_TEXT):
        tag.decompose()
    for link in soup.find_all("a", href=True):
        link["href"] = urljoin(url, link["href"])
    for img in soup.find_all("img"):
        site_name = (img.get("alt") or "").strip()
        if site_name:
            img.replace_with(site_name)
        else:
            img.decompose()
    text = MarkdownConverter(heading_style="ATX", bullets="-").convert_soup(soup)
    text = re.sub(r"[ \t]+\n", "\n", text)
    return title, re.sub(r"\n{3,}", "\n\n", text).strip()


# What this component offers the model, in the order it reads them; the
# assembly adds them to core's registry (core/tools.py, add)
TOOLS = (web_search, web_fetch)
