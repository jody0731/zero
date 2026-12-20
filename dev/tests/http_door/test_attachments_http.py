"""HTTP door streaming attachment relay, XSS hygiene, and live browser tests."""

import http.client
from io import BytesIO
import json
import os
import struct
import subprocess
import sys
import threading
import time
import zlib
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlencode

import pytest

from apps.http_door.door import ATTACHMENT_CSP, Door, Handler
from apps.http_door.guard import sign_in_code
from browser_env import node_env
from client.connection import (
    Connection, NotRunning, ProtocolError, read_token, request,
)
import assembly
import settings
from dev.evalkit.scripted import ScriptedModel
from dev.tests.attachments.svg_fixtures import (
    COMMENTED_XML,
    SVG_LICENSE_BYTES,
    WHITESPACE_PADDED_SVG,
    svg_with_license,
)
from protocol import version
from server.main import build_runtime
from server.server import Server

HERE = Path(__file__).parent


def tiny_png():
    """Minimal valid 1x1 PNG bytes."""
    def chunk(tag, data):
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    raw = zlib.compress(b"\x00\xff\x00\x00")
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", raw)
        + chunk(b"IEND", b"")
    )


def pair_cookie(port, paths):
    """Sign in to the door and return a valid browser Cookie header value."""
    code = sign_in_code(read_token(paths.app_token))
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        conn.request("GET", f"/?sign_in={code}")
        resp = conn.getresponse()
        resp.read()
        assert resp.status == 303
        cookies = [
            value.split(";", 1)[0]
            for header, value in resp.getheaders()
            if header.lower() == "set-cookie"
        ]
        return "; ".join(cookies)
    finally:
        conn.close()


def http_call(port, method, path, *, cookie, body=None, headers=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
    try:
        req_headers = {"Cookie": cookie, **(headers or {})}
        conn.request(method, path, body=body, headers=req_headers)
        resp = conn.getresponse()
        data = resp.read()
        return resp.status, dict(resp.getheaders()), data
    finally:
        conn.close()


def header_ci(headers, name):
    target = name.lower()
    for key, value in headers.items():
        if key.lower() == target:
            return value
    return None


@pytest.mark.parametrize("name, data, media_type", [
    pytest.param("drawing.SVG", svg_with_license(0), "image/svg+xml", id="suffix"),
    pytest.param("looks-like.png", svg_with_license(0), "image/svg+xml", id="root"),
    pytest.param("looks-like.png", svg_with_license(SVG_LICENSE_BYTES[0]),
                 "image/svg+xml", id="license"),
    pytest.param("looks-like.png", svg_with_license(SVG_LICENSE_BYTES[1]),
                 "image/svg+xml", id="root-past-cap"),
    pytest.param("drawing.png", WHITESPACE_PADDED_SVG,
                 "image/svg+xml", id="whitespace-only-prefix"),
    pytest.param("looks-like.png", COMMENTED_XML, "image/png", id="comments-non-svg"),
    pytest.param("sample.png", tiny_png(), "image/png", id="raster"),
])
@pytest.mark.parametrize("head_only", [False, True])
def test_http_attachment_probes_legacy_raster_hints_without_a_socket(
    name, data, media_type, head_only,
):
    attachment = {
        "name": name, "media_type": "image/png", "size_bytes": len(data),
    }
    lengths = []

    def read_chunk(attachment_id, *, session, length):
        lengths.append(length)
        return data[:length], len(data), len(data) <= length

    connection = SimpleNamespace(
        get_attachment=lambda *args, **fields: attachment,
        read_attachment_chunk=read_chunk,
        iter_attachment=lambda *args, **fields: iter((data,)),
    )
    statuses = []
    headers = {}
    handler = SimpleNamespace(
        server=SimpleNamespace(connection=lambda: connection),
        headers={},
        send_response=statuses.append,
        send_header=headers.__setitem__,
        end_headers=lambda: None,
        wfile=BytesIO(),
    )
    handler.security_headers = lambda: Handler.security_headers(handler)
    start = time.perf_counter()
    Handler.get_attachment(
        handler, "drawing", {}, head_only=head_only,
    )
    if data == COMMENTED_XML:
        assert time.perf_counter() - start < 0.05
    assert statuses == [200]
    assert lengths == ([] if name.endswith(".SVG") else [65_536])
    assert handler.wfile.getvalue() == (b"" if head_only else data)
    assert headers["Content-Type"] == media_type
    if media_type == "image/svg+xml":
        assert headers["Content-Disposition"].startswith("attachment;")
        assert headers["Content-Security-Policy"] == ATTACHMENT_CSP
    else:
        assert headers["Content-Disposition"].startswith("inline;")
    assert headers["X-Content-Type-Options"] == "nosniff"


@pytest.fixture
def live_door(paths, tmp_path):
    """Real server + real HTTP door for direct HTTP relay/security tests."""
    work = tmp_path / "work"
    work.mkdir()
    model = ScriptedModel([{"content": "ok"}])

    def make_session(sid, info, log=None, ask=None):
        kwargs = {} if ask is None else {"ask": ask}
        return assembly.server_session(
            paths, sid, info, log=log, client=model,
            instructions=None, workspace=work,
            workspace_writes=True, **kwargs,
        )

    runtime = build_runtime(
        paths, make_session, config=settings.Config(paths.home / "config.toml"),
        model="scripted", default_model="scripted",
    )
    server = Server(runtime, paths)
    ready = threading.Event()
    server_thread = threading.Thread(
        target=server.serve, kwargs={"ready": ready}, daemon=True,
    )
    server_thread.start()
    assert ready.wait(10)

    door = Door(paths, 0, ensure=lambda: None)
    door_thread = threading.Thread(target=door.serve, daemon=True)
    door_thread.start()
    try:
        yield server, door, paths, work
    finally:
        door.stop()
        door_thread.join(10)
        server.stop()
        server_thread.join(15)


def test_http_door_streaming_upload_range_xss_and_refused_add(live_door):
    _server, door, paths, _work = live_door
    cookie = pair_cookie(door.port, paths)

    # 1. Stream > 1 MiB (~1.43 MiB, above MAX_BODY = 1 MiB) via POST /api/attachments
    big_blob = (b"0123456789abcdef" * 64) * 1400
    assert len(big_blob) > (1 << 20)
    status, _hdrs, raw = http_call(
        door.port, "POST",
        "/api/attachments?name=large.bin&media_type=application/octet-stream",
        cookie=cookie,
        body=big_blob,
        headers={"Content-Type": "application/octet-stream"},
    )
    assert status == 200, raw
    uploaded = json.loads(raw)
    assert uploaded["ok"] is True
    att_id = uploaded["attachment"]["attachment_id"]
    assert uploaded["attachment"]["size_bytes"] == len(big_blob)

    # 2. Full GET stream returns exact bytes + attachment disposition & sandboxed CSP
    status, hdrs, body = http_call(
        door.port, "GET", f"/api/attachments/{att_id}", cookie=cookie,
    )
    assert status == 200
    assert body == big_blob
    assert header_ci(hdrs, "Accept-Ranges") == "bytes"
    assert header_ci(hdrs, "Content-Disposition").startswith("attachment;")
    assert header_ci(hdrs, "Content-Security-Policy") == ATTACHMENT_CSP

    # 3. Range 206 Partial Content (prefix, suffix, and 416 invalid)
    status, hdrs, part = http_call(
        door.port, "GET", f"/api/attachments/{att_id}",
        cookie=cookie, headers={"Range": "bytes=100-199"},
    )
    assert status == 206
    assert part == big_blob[100:200]
    assert header_ci(hdrs, "Content-Range") == f"bytes 100-199/{len(big_blob)}"

    status, hdrs, tail = http_call(
        door.port, "GET", f"/api/attachments/{att_id}",
        cookie=cookie, headers={"Range": "bytes=-32"},
    )
    assert status == 206
    assert tail == big_blob[-32:]

    status, hdrs, _ = http_call(
        door.port, "GET", f"/api/attachments/{att_id}",
        cookie=cookie, headers={"Range": f"bytes={len(big_blob) + 10}-"},
    )
    assert status == 416

    for bad_range in ("bytes=abc-def", "bytes=-", "malformed"):
        status, _hdrs, _ = http_call(
            door.port, "GET", f"/api/attachments/{att_id}",
            cookie=cookie, headers={"Range": bad_range},
        )
        assert status == 416, bad_range

    # Non-bytes unit and multi-range headers fall back to 200 OK full body
    for fallback_range in ("items=0-5", "bytes=0-50, 100-150"):
        status, _hdrs, full = http_call(
            door.port, "GET", f"/api/attachments/{att_id}",
            cookie=cookie, headers={"Range": fallback_range},
        )
        assert status == 200, fallback_range
        assert full == big_blob

    # 4. Safe inline allowlist vs forced attachment + sandboxed CSP on SVG & HTML
    png_bytes = tiny_png()
    status, _, raw = http_call(
        door.port, "POST",
        "/api/attachments?name=pic.png&media_type=image/png",
        cookie=cookie, body=png_bytes, headers={"Content-Type": "image/png"},
    )
    assert status == 200
    png_id = json.loads(raw)["attachment"]["attachment_id"]
    status, hdrs, body = http_call(
        door.port, "GET", f"/api/attachments/{png_id}", cookie=cookie,
    )
    assert status == 200 and body == png_bytes
    assert header_ci(hdrs, "Content-Disposition").startswith("inline;")

    # ?download=1 overrides safe inline media to attachment + sandboxed CSP
    status, hdrs, _ = http_call(
        door.port, "GET", f"/api/attachments/{png_id}?download=1", cookie=cookie,
    )
    assert status == 200
    assert header_ci(hdrs, "Content-Disposition").startswith("attachment;")
    assert header_ci(hdrs, "Content-Security-Policy") == ATTACHMENT_CSP

    svg_bytes = b'<svg xmlns="http://www.w3.org/2000/svg"></svg>'
    status, _, raw = http_call(
        door.port, "POST", "/api/attachments?name=drawing.SVG",
        cookie=cookie, body=svg_bytes,
        headers={"Content-Type": "application/octet-stream"},
    )
    assert status == 200
    svg_attachment = json.loads(raw)["attachment"]
    assert svg_attachment["media_type"] == "image/svg+xml"
    status, hdrs, body = http_call(
        door.port, "GET", f"/api/attachments/{svg_attachment['attachment_id']}",
        cookie=cookie,
    )
    assert status == 200 and body == svg_bytes
    assert header_ci(hdrs, "Content-Type") == "image/svg+xml"
    assert header_ci(hdrs, "Content-Disposition").startswith("attachment;")
    assert header_ci(hdrs, "Content-Security-Policy") == ATTACHMENT_CSP
    assert header_ci(hdrs, "X-Content-Type-Options") == "nosniff"

    for fname, ctype, payload in (
        ("evil.svg", "image/svg+xml", b"<svg onload=alert(1)></svg>"),
        ("evil.html", "text/html", b"<html><script>alert(1)</script></html>"),
        ("script.js", "text/javascript", b"alert(1)"),
    ):
        status, _, raw = http_call(
            door.port, "POST",
            f"/api/attachments?name={fname}&media_type={ctype}",
            cookie=cookie, body=payload, headers={"Content-Type": ctype},
        )
        assert status == 200, (fname, raw)
        eid = json.loads(raw)["attachment"]["attachment_id"]
        status, hdrs, _ = http_call(
            door.port, "GET", f"/api/attachments/{eid}", cookie=cookie,
        )
        assert status == 200
        assert header_ci(hdrs, "Content-Disposition").startswith("attachment;"), fname
        assert header_ci(hdrs, "Content-Security-Policy") == ATTACHMENT_CSP, fname
        assert header_ci(hdrs, "X-Content-Type-Options") == "nosniff", fname

    # 5. Soft cap 413 + over_limit flag + allow_over_limit=1 override
    conn = Connection(paths)
    conn.set_setting("max_attachment_megabytes", 1)
    over_blob = b"A" * (1100 * 1024)
    status, _, raw = http_call(
        door.port, "POST",
        "/api/attachments?name=over.bin&media_type=application/octet-stream",
        cookie=cookie, body=over_blob,
        headers={"Content-Type": "application/octet-stream"},
    )
    assert status == 413, raw
    err = json.loads(raw)
    assert err["ok"] is False and err.get("over_limit") is True

    status, _, raw = http_call(
        door.port, "POST",
        "/api/attachments?name=over.bin&media_type=application/octet-stream"
        "&allow_over_limit=1",
        cookie=cookie, body=over_blob,
        headers={"Content-Type": "application/octet-stream"},
    )
    assert status == 200, raw
    assert json.loads(raw)["attachment"]["size_bytes"] == len(over_blob)

    # 6. Host-path attachment/add is explicitly refused over HTTP (403)
    status, _, raw = http_call(
        door.port, "POST", "/api/request",
        cookie=cookie,
        body=json.dumps({
            "message": "attachment/add",
            "path": "/etc/hostname",
        }).encode(),
        headers={"Content-Type": "application/json"},
    )
    assert status == 403, raw


def test_browser_control_requests_are_always_relayed(
    live_door, tmp_path, monkeypatch,
):
    server, door, paths, work = live_door
    cookie = pair_cookie(door.port, paths)

    seen = []
    real_reply_to = server.reply_to

    def capture(name, req, proto, principal=None):
        seen.append((name, dict(req), principal))
        return real_reply_to(name, req, proto, principal=principal)

    monkeypatch.setattr(server, "reply_to", capture)

    # 1. Paired /api/request omitting "source" stamps "web" & sets relayed=True
    conn_http = http.client.HTTPConnection("127.0.0.1", door.port, timeout=15)
    try:
        conn_http.request(
            "POST", "/api/request",
            body=json.dumps({
                "message": "session/send",
                "text": "hello",
                "workspace": str(work),
            }).encode(),
            headers={
                "Cookie": cookie,
                "Content-Type": "application/json",
            },
        )
        resp = conn_http.getresponse()
        body = json.loads(resp.read())
        assert resp.status == 200 and body["ok"] is True
    finally:
        conn_http.close()

    send_calls = [row for row in seen if row[0] == "session/send"]
    assert send_calls
    _name, req, principal = send_calls[-1]
    assert req.get("source") == "web"
    assert principal is not None and principal.relayed is True

    # A relayed door connection cannot add an attachment by host path.
    connection = door.connection()
    assert connection.relayed is True
    sample = tmp_path / "local.txt"
    sample.write_text("secret")
    with pytest.raises(ProtocolError, match="direct local user client"):
        connection.add_attachment(str(sample))

    # 3. Non-boolean relayed field is rejected cleanly by the server.
    bad = request(paths.socket, {
        "message": "server/hello",
        "protocol": version.PROTOCOL,
        "relayed": "yes",
    })
    assert bad["ok"] is False and "boolean" in bad["error"]


def test_live_browser_attachments_deliverables_suggestions_and_capabilities(
    paths, tmp_path,
):
    """Unconditional Playwright end-to-end test for Wave 4 Web UI."""
    work = tmp_path / "work"
    work.mkdir()
    pdf_path = work / "report.pdf"
    pdf_path.write_bytes(b"%PDF-1.4\n% minimal report\n%%EOF\n")

    suggestion_html = (
        '<div class="chips">'
        '<a href="https://example.test/search?q=alpha">Alpha query</a>'
        '<a href="https://example.test/search?q=beta">Beta query</a>'
        "</div>"
    )
    script = [
        {"content": "Got your image."},
        {
            "tools": [
                ("search_web", {"query": "alpha"}),
                ("present_file", {"path": str(pdf_path)}),
            ],
        },
        {"content": "Here is your report and search summary."},
        {"content": "Second turn after rewind."},
    ]
    serve = HERE.parent / "serve_scripted.py"
    cfg_path = tmp_path / "browser-script.json"
    cfg_path.write_text(json.dumps({
        "workspace": str(work),
        "script": script,
        "shared_script": True,
        "use_config": True,
        "fake_search": {
            "sources": [{"url": "https://example.test/a", "title": "Alpha"}],
            "queries": ["alpha", "beta"],
            "html": suggestion_html,
        },
    }))
    proc = subprocess.Popen(
        [sys.executable, str(serve), str(cfg_path)],
        env={**os.environ, "ZERO_HOME": str(paths.home)},
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    deadline = time.monotonic() + 15
    while True:
        try:
            reply = request(
                paths.socket,
                {"message": "server/hello", "protocol": version.PROTOCOL},
                1,
            )
            assert reply.get("ok")
            break
        except (NotRunning, OSError):
            if time.monotonic() > deadline or proc.poll() is not None:
                proc.kill()
                raise AssertionError("scripted server did not start")
            time.sleep(0.05)

    door = Door(paths, 0, ensure=lambda: None)
    door_thread = threading.Thread(target=door.serve, daemon=True)
    door_thread.start()
    try:
        # Set 1 MiB soft cap so the browser test exercises "Attach anyway" cleanly
        conn = Connection(paths)
        conn.set_setting("max_attachment_megabytes", 1)

        png_file = tmp_path / "sample.png"
        png_file.write_bytes(tiny_png())
        svg_file = tmp_path / "drawing.svg"
        svg_file.write_bytes(svg_with_license(0))
        svg_paths = [str(svg_file)]
        for size in SVG_LICENSE_BYTES:
            disguised_svg = tmp_path / f"drawing-license-{size}.png"
            disguised_svg.write_bytes(svg_with_license(size))
            svg_paths.append(str(disguised_svg))
        padded_svg = tmp_path / "drawing.png"
        padded_svg.write_bytes(WHITESPACE_PADDED_SVG)
        svg_paths.append(str(padded_svg))
        over_file = tmp_path / "oversize.bin"
        over_file.write_bytes(b"Z" * (1100 * 1024))

        code = sign_in_code(read_token(paths.app_token))
        query = urlencode({"sign_in": code, "workspace": str(work)})
        entry = tmp_path / "attachments-browser.json"
        entry.write_text(json.dumps({
            "url": f"http://zero.localhost:{door.port}/?{query}",
            "png": str(png_file),
            "svg": svg_paths,
            "database": str(paths.state / "state.sqlite"),
            "over": str(over_file),
        }))
        entry.chmod(0o600)

        result = subprocess.run(
            ["node", str(HERE / "browser_attachments.mjs"), str(entry)],
            cwd="/tmp", env=node_env(), capture_output=True, text=True, timeout=120,
        )
        assert result.returncode == 0, result.stdout + result.stderr
    finally:
        door.stop()
        door_thread.join(10)
        proc.terminate()
        try:
            proc.wait(15)
        except subprocess.TimeoutExpired:
            proc.kill()
