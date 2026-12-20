"""CLI Wave 4 tests: --attach, --force, attachment-only send, attachment subcommands,
model utilities, 5-capability session set, deliverables, and Search Suggestions."""

import json
import threading
from pathlib import Path

import pytest

import assembly
import settings
from apps.cli import commands
from apps.cli import main as zero_main
from client.connection import Connection, NotRunning, ProtocolError
from components.model.apis.search import (
    SearchResponse, SearchSuggestions, Source,
)
from components.web import tool as web_tool
from components.web.search import SearchService
from dev.evalkit.scripted import ScriptedModel
from server.main import build_runtime
from server.server import Server


@pytest.fixture
def cli_server(paths, tmp_path, monkeypatch):
    work = tmp_path / "work"
    work.mkdir()
    report = work / "summary.txt"
    report.write_text("deliverable body\n")

    class FakeSearchApi:
        NAME = "fake_search"
        MAX_RESULTS = 20

        def search(self, service, query, count, seconds, transport, check):
            return SearchResponse(
                sources=[Source(url="https://example.test/docs", title="Docs")],
                suggestions=SearchSuggestions(
                    web_search_queries=("docs",),
                    rendered_content=(
                        '<a href="https://example.test/docs">Read docs</a>'
                    ),
                ),
            )

    fake_svc = SearchService(
        name="tavily", title="Offline Search",
        url="https://example.test/search", api=FakeSearchApi(),
    )
    monkeypatch.setattr(web_tool, "available_services", lambda: {"tavily": fake_svc})

    replies = [
        {"content": "Received both attachments."},
        {
            "tools": [
                ("search_web", {"query": "docs"}),
                ("present_file", {"path": str(report)}),
            ],
        },
        {"content": "Delivered summary."},
    ]
    model = ScriptedModel(replies)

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
    svc = Server(runtime, paths)
    ready = threading.Event()
    thread = threading.Thread(
        target=svc.serve, kwargs={"ready": ready}, daemon=True,
    )
    thread.start()
    assert ready.wait(10)
    try:
        yield Connection(paths, source="cli-test"), work, paths
    finally:
        svc.stop()
        thread.join(15)


def test_cli_attachment_subcommands_and_streaming_roundtrip(cli_server, tmp_path):
    conn, _work, _paths = cli_server
    src = tmp_path / "payload.bin"
    raw_bytes = b"hello-attachment-bytes" * 100
    src.write_bytes(raw_bytes)

    # zero attachment add --json
    out = []
    assert commands.run(
        ["attachment", "add", str(src), "--json"], conn, out=out.append,
    ) == 0
    added = json.loads(out[0])
    assert added["ok"] is True
    aid = added["attachment"]["attachment_id"]

    # zero attachment list --staged --json
    out = []
    assert commands.run(
        ["attachment", "list", "--staged", "--json"], conn, out=out.append,
    ) == 0
    listed = json.loads(out[0])
    assert any(row["attachment_id"] == aid for row in listed["attachments"])

    # zero attachment get --output downloads exact bytes atomically
    dest = tmp_path / "exported.bin"
    out = []
    assert commands.run(
        ["attachment", "get", aid, "--output", str(dest), "--json"],
        conn, out=out.append,
    ) == 0
    assert dest.read_bytes() == raw_bytes

    # zero attachment prune --json
    out = []
    assert commands.run(["attachment", "prune", "--json"], conn, out=out.append) == 0
    assert json.loads(out[0])["ok"] is True


def test_cli_send_repeatable_attach_force_deliverables_and_utilities(
    cli_server, tmp_path,
):
    conn, work, _paths = cli_server
    conn.set_setting("max_attachment_megabytes", 1)
    a1 = tmp_path / "one.txt"
    a1.write_text("alpha")
    a2 = tmp_path / "two.bin"
    a2.write_bytes(b"B" * (1100 * 1024))

    # Over-cap without --force fails cleanly
    out = []
    assert commands.run(
        ["session", "send", "--cd", str(work), "--attach", str(a2)],
        conn, out=out.append,
    ) == 1

    # Attachment-only send with repeatable --attach and --force succeeds
    out = []
    assert commands.run(
        [
            "session", "send", "--cd", str(work),
            "--attach", str(a1), "--attach", str(a2), "--force", "--json",
        ],
        conn, out=out.append,
    ) == 0
    first = json.loads(out[0])
    assert first["outcome"] == "answered"
    assert first["answer"] == "Received both attachments."
    sid = first["session"]

    # Second turn: deliverable + Search Suggestions printed cleanly
    out = []
    assert commands.run(
        ["session", "send", "search and present", "--session", sid],
        conn, out=out.append,
    ) == 0
    combined = "\n".join(out)
    assert "Delivered summary." in combined
    assert "[attachment]" in combined and "summary.txt" in combined
    assert "Search suggestions: Read docs (https://example.test/docs)" in combined

    # zero session set supports all 5 capability flags
    out = []
    assert commands.run(
        [
            "session", "set", sid,
            "--search-service", "off",
            "--stt-service", "off",
            "--tts-service", "off",
            "--image-service", "off",
            "--video-service", "off",
            "--json",
        ],
        conn, out=out.append,
    ) == 0
    set_reply = json.loads(out[0])["set"]
    for cap in (
        "search_service", "stt_service", "tts_service",
        "image_service", "video_service",
    ):
        assert set_reply[cap] == "off"

    # zero model utilities --json reports all 5 capabilities cleanly
    out = []
    assert commands.run(["model", "utilities", "--json"], conn, out=out.append) == 0
    util = json.loads(out[0])
    caps = util["capabilities"]
    assert set(caps) == {
        "search_service", "stt_service", "tts_service",
        "image_service", "video_service",
    }
    assert caps["search_service"]["implemented"] is True
    assert caps["stt_service"]["implemented"] is True
    for cap in ("tts_service", "image_service", "video_service"):
        assert caps[cap]["implemented"] is True
        assert caps[cap]["available"] is False


def test_cli_top_level_attach_without_p_routes_to_send():
    _parser, args = zero_main.parser_for(["--attach", "a.png", "--force"])
    assert args.command is None
    assert args.p is None
    assert args.attach == ["a.png"]
    assert args.force is True


def test_cli_top_level_empty_prompt_exits_cleanly(cli_server, capsys):
    _conn, _work, _paths = cli_server
    code = zero_main.main(["-p", ""], systemd=False)
    err = capsys.readouterr().err
    assert code == 1
    assert "send needs TEXT or --attach PATH" in err


def test_render_attachment_line_supports_path_only_reference():
    from client import render

    line = render.attachment_line({
        "name": "report.pdf",
        "media_type": "application/pdf",
        "size_bytes": 2048,
        "attachment_id": "",
        "path": "exports/report.pdf",
    })
    assert "report.pdf" in line
    assert "exports/report.pdf" in line


def test_connection_features_cache_and_invalidation(cli_server, monkeypatch):
    conn, _work, _paths = cli_server
    assert conn.has_feature("attachments") is True
    assert conn._features is not None

    # NotRunning invalidates the cached feature set
    def boom(*_args, **_kwargs):
        raise NotRunning("down")

    monkeypatch.setattr("client.connection.request", boom)
    with pytest.raises(NotRunning):
        conn.call({"message": "server/hello"})
    assert conn._features is None
