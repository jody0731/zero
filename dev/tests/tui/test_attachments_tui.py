"""TUI Wave 4 tests: /attach, soft-cap override, chips, rewind/withdrawn restore,
deliverables, Search Suggestions, 5-capability Settings, and non-blocking stop."""

import threading
import time
from pathlib import Path

import pytest

from apps.tui import controller
from apps.tui.app import ZeroApp
from apps.tui.dialogs import ChoiceView, PromptView
from apps.tui.requests import Requests
from apps.tui.settings_view import SessionRow, SettingsView
from apps.tui.widgets import MessageBox, Transcript
from client.connection import ProtocolError
from helpers import entry_records
from test_tui import FakeZeroServer, MODES, drive, row, shown, until, wire_event


class AttachmentFakeServer(FakeZeroServer):
    def __init__(self, sessions, logs):
        super().__init__(sessions, logs)
        self.staged = {}
        self.over_limit_paths = set()
        self.rewind_reply = {"text": "rewound text", "attachments": []}
        self.stopped_sessions = []

    def add_attachment(self, path, name=None, media_type=None,
                       allow_over_limit=False):
        if path in self.over_limit_paths and not allow_over_limit:
            raise ProtocolError("file exceeds soft cap", over_limit=True)
        aid = f"att_{len(self.staged) + 1}"
        meta = {
            "attachment_id": aid,
            "name": name or Path(path).name,
            "media_type": media_type or "text/plain",
            "size_bytes": 128,
            "state": "staged",
        }
        self.staged[aid] = meta
        return meta

    def get_attachment(self, attachment_id, session=None):
        if attachment_id in self.staged:
            return self.staged[attachment_id]
        return {
            "attachment_id": attachment_id,
            "name": f"{attachment_id}.bin",
            "media_type": "application/octet-stream",
            "size_bytes": 42,
            "state": "claimed",
        }

    def rewind(self, sid, seq):
        return self.rewind_reply

    def stop(self, sid):
        self.stopped_sessions.append(sid)
        return {"stopped": True, "withdrawn": []}


def test_tui_requests_upload_lane_never_blocks_urgent_stop():
    delivered = []
    requests = Requests(lambda fn, arg: (delivered.append(arg), fn(arg)))
    upload_started = threading.Event()
    release_upload = threading.Event()
    stop_done = threading.Event()

    def slow_upload():
        upload_started.set()
        release_upload.wait(5)
        return "uploaded"

    def fast_stop():
        return "stopped"

    try:
        requests.submit(slow_upload, then=lambda r: None, lane="upload")
        assert upload_started.wait(2)
        t0 = time.monotonic()
        requests.submit(
            fast_stop,
            then=lambda r: stop_done.set(),
            lane="urgent",
        )
        assert stop_done.wait(1.0), "urgent stop was blocked by slow upload"
        assert time.monotonic() - t0 < 0.8
    finally:
        release_upload.set()
        assert requests.wait_answered(5)
        requests.stop()


def test_tui_attach_soft_cap_attachment_only_send_and_restore(tmp_path):
    sample = tmp_path / "notes.txt"
    sample.write_text("hello")
    over = tmp_path / "huge.bin"
    over.write_bytes(b"x" * 64)

    zero = AttachmentFakeServer([row("a", "here", workspace=str(tmp_path))], {"a": []})
    zero.over_limit_paths.add(str(over.resolve()))
    app = ZeroApp(zero, str(tmp_path), session="a", defaults={"modes": MODES})

    async def steps(pilot):
        await until(pilot, lambda: app.lists.sessions and app.opening is None)
        field = app.view.query_one("#message", MessageBox)
        field.focus()

        # 1. /attach stages a chip
        field.value = f"/attach {sample}"
        await pilot.press("enter")
        await until(pilot, lambda: len(app.staged_attachments) == 1)
        assert "notes.txt" in shown(app.view.query_one("#attachments"))

        # 2. /attach over soft cap opens ChoiceView -> "Attach anyway" retries
        field.value = f"/attach {over}"
        await pilot.press("enter")
        await until(pilot, lambda: isinstance(app.screen, ChoiceView))
        await pilot.press("enter")
        await until(
            pilot,
            lambda: app.screen is app.view and len(app.staged_attachments) == 2,
        )

        # 3. Attachment-only send (blank message!) passes attachment IDs & clears chips
        assert field.value == ""
        await pilot.press("enter")
        await until(pilot, lambda: len(zero.sent) == 1)
        sent_text, sent_opts = zero.sent[0]
        assert sent_text == ""
        assert sent_opts["attachments"] == ["att_1", "att_2"]
        await until(pilot, lambda: not app.staged_attachments)

        # Ctrl+C stops the live reply, keeping the next draft.
        await until(pilot, lambda: app.client.running)
        field.value = "Next text"
        await pilot.press("ctrl+c")
        await until(pilot, lambda: zero.stopped_sessions == ["a"])
        assert field.value == "Next text"

        # The watch gives the withdrawn message and attachment back.
        event = {
            "withdrawn": [{
                "id": "m1", "source": zero.source,
                "text": "queued note", "attachments": ["att_1"],
            }],
        }
        app.client.event(event)
        app.followed(event)
        await until(pilot, lambda: len(app.staged_attachments) == 1)
        assert app.staged_attachments[0]["attachment_id"] == "att_1"
        assert field.value == "queued note\n\nNext text"

        # 5. Rewind restores attachments into chips
        zero.rewind_reply = {"text": "before rewind", "attachments": ["att_2"]}
        app.rewind_to("a", 1)
        await until(
            pilot,
            lambda: (
                field.value == "before rewind"
                and any(
                    a["attachment_id"] == "att_2" for a in app.staged_attachments
                )
            ),
        )
        await pilot.press("ctrl+d")

    drive(app, steps)


@pytest.mark.parametrize("action", ["send", "remove", "metadata-failed", "upload-full"])
def test_withdrawal_stages_ids_before_metadata_and_only_enriches_remaining_chips(
    tmp_path, action,
):
    metadata_started, upload_started, release_upload = (threading.Event() for _ in range(3))
    looked_up = []

    class SlowMetadata(AttachmentFakeServer):
        def get_attachment(self, attachment_id, session=None):
            assert session == "a"
            looked_up.append(attachment_id)
            metadata_started.set()
            assert release_upload.wait(5)
            if action == "metadata-failed":
                raise ProtocolError("Attachment metadata unavailable")
            return super().get_attachment(attachment_id, session)

    zero = SlowMetadata([row("a", "here", workspace=str(tmp_path))], {"a": []})
    app = ZeroApp(zero, str(tmp_path), session="a")

    def occupy_upload():
        upload_started.set()
        assert release_upload.wait(5)

    async def steps(pilot):
        field = app.view.query_one("#message", MessageBox)
        field.value = "next draft"
        newer = {"attachment_id": "next", "name": "newer.txt", "size_bytes": 8}
        app.staged_attachments = [newer]
        if action == "upload-full":
            app.request(occupy_upload, lane="upload")
            await until(pilot, upload_started.is_set)
            for _ in range(app.requests.lanes["upload"].maxsize):
                app.request(lambda: None, lane="upload")

        event = {"withdrawn": [
            {"id": "first", "text": "first text", "source": zero.source,
             "attachments": ["file-1", "file-2"]},
            {"id": "second", "text": "second text", "source": zero.source,
             "attachments": ["file-2"]},
        ]}
        app.client.event(event)
        app.followed(event)
        merged = "first text\n\nsecond text\n\nnext draft"
        assert field.value == merged
        assert app.staged_attachments == [
            {"attachment_id": "file-1", "name": "file-1", "size_bytes": 0},
            {"attachment_id": "file-2", "name": "file-2", "size_bytes": 0},
            newer,
        ]
        if action != "upload-full":
            await until(pilot, metadata_started.is_set)
        if action in ("send", "upload-full"):
            await pilot.press("enter")
            await until(pilot, lambda: len(zero.sent) == 1)
            text, options = zero.sent[0]
            assert text == merged and options["attachments"] == ["file-1", "file-2", "next"]
            assert app.staged_attachments == []
        elif action == "remove":
            app.handle_attach("remove 1")

        release_upload.set()
        await until(pilot, lambda: app.requests.open == 0)
        await pilot.pause()
        if action == "remove":
            assert [(item["attachment_id"], item["name"]) for item in app.staged_attachments] == [
                ("file-2", "file-2.bin"), ("next", "newer.txt"),
            ]
        elif action == "metadata-failed":
            assert [item["name"] for item in app.staged_attachments] == [
                "file-1", "file-2", "newer.txt",
            ]
        else:
            assert app.staged_attachments == []
        assert looked_up == ([] if action == "upload-full" else ["file-1", "file-2"])

    try:
        drive(app, steps)
    finally:
        release_upload.set()


@pytest.mark.parametrize(("session", "failure"), [
    ("a", "effort"), ("a", "refused"), (None, "effort"), (None, "refused"),
    (None, "full"),
])
def test_rejected_composer_sends_return_text_and_attachments(tmp_path, session, failure):
    started = threading.Event()
    release = threading.Event()
    attempts = []
    warnings = []
    model = "deepseek/swift"

    class Blocked(AttachmentFakeServer):
        def _wait_for_release(self):
            started.set()
            assert release.wait(5)

        def features(self, model, *args, **options):
            if failure == "effort":
                self._wait_for_release()
            return super().features(model, *args, **options)

        def send(self, text, **options):
            attempts.append(text)
            if text == "A":
                self._wait_for_release()
                raise ProtocolError("Send refused")
            return super().send(text, **options)

    zero = Blocked([row("a", "here", workspace=str(tmp_path))] if session else [], {})
    if failure == "effort":
        zero.effort_support = {(model, True): {"high": False}}
    app = ZeroApp(zero, str(tmp_path), session=session, model=model)
    app.notify = lambda text, **options: warnings.append(text)

    def staged_names():
        return [item["name"] for item in app.staged_attachments]

    async def stage(pilot, name):
        path = tmp_path / name
        path.write_text(name)
        app.stage_file(path)
        await until(pilot, lambda: name in staged_names())

    async def steps(pilot):
        field = app.view.query_one("#message", MessageBox)
        if session is None:
            app.client.thinking_effort = "high"
        await stage(pilot, "a.txt")
        field.value = "A"
        await pilot.press("enter")
        await until(pilot, started.is_set)
        assert field.value == "" and staged_names() == []
        if session is None:
            await stage(pilot, "b.txt")
            field.value = "B"
            if failure == "full":
                for _ in range(app.requests.waiting.maxsize - app.requests.waiting.qsize()):
                    app.request(lambda: None)
            await pilot.press("enter")
            if failure == "full":
                assert field.value == "B" and staged_names() == ["b.txt"]
            else:
                assert field.value == "" and staged_names() == []
        field.value = "\n\n".join(filter(None, [field.value, "C"]))
        await stage(pilot, "c.txt")
        release.set()
        restored = ["A", "B", "C"] if session is None else ["A", "C"]
        await until(pilot, lambda: field.value == "\n\n".join(restored))
        assert staged_names() == [f"{name.lower()}.txt" for name in restored]
        assert app.client.session == session
        assert attempts == ([] if failure == "effort" else ["A"])
        assert zero.sent == []
        assert len(warnings) == (2 if failure == "full" else 1)
        assert all("Draft restored." in warning for warning in warnings)

    try:
        drive(app, steps)
    finally:
        release.set()


def test_tui_transcript_renders_deliverables_and_search_suggestions():
    transcript = Transcript()
    tool_record = {
        "seq": 5,
        "entry": {
            "id": "e-tool-5",
            "type": "tools/result",
            "origin": "tool",
            "created_at": "2026-11-24T00:00:00+00:00",
            "fields": {
                "call": "c1",
                "tool": "search_web",
                "ran": True,
                "result": "1. Alpha",
                "fields": {
                    "web_search_queries": ["alpha"],
                    "search_suggestions_html": (
                        '<a href="https://example.test/q">Alpha link</a>'
                    ),
                },
            },
            "entries": [{
                "type": "attachments/file",
                "origin": None,
                "fields": {
                    "attachment_id": "att_deliv",
                    "name": "report.pdf",
                    "media_type": "application/pdf",
                    "size_bytes": 2048,
                    "sha256": "0" * 64,
                },
            }],
        },
    }
    blocks = transcript.blocks(tool_record, "terminal-1")
    texts = [str(block.render()) for block in blocks]
    joined = "\n".join(texts)
    assert "report.pdf" in joined
    assert "Alpha link" in joined and "https://example.test/q" in joined


def test_tui_settings_five_capabilities_dropdowns_and_live_session_set():
    zero = AttachmentFakeServer([row("a", "here")], {"a": []})
    app = ZeroApp(zero, "/w", session="a", defaults={"modes": MODES})

    async def steps(pilot):
        await until(pilot, lambda: app.lists.sessions)
        await pilot.press(*"/settings", "enter")
        await until(pilot, lambda: isinstance(app.screen, SettingsView))
        view = app.screen
        await until(pilot, lambda: bool(view.rows))

        session_names = [r.name for r in view.rows if isinstance(r, SessionRow)]
        for cap in (
            "search_service", "stt_service", "tts_service",
            "image_service", "video_service",
        ):
            assert cap in session_names
            assert any(
                not isinstance(r, SessionRow)
                and getattr(r, "name", None) == cap
                for r in view.rows
            )

        # Current session -> search_service picker: ChoiceView, never PromptView
        search_idx = next(
            i for i, r in enumerate(view.rows)
            if isinstance(r, SessionRow) and r.name == "search_service"
        )
        view.selected = search_idx
        await pilot.press("enter")
        await until(pilot, lambda: isinstance(app.screen, ChoiceView))
        assert not isinstance(app.screen, PromptView)
        # Options: Auto, Tavily, Off -> move down twice to Off
        await pilot.press("down", "down", "enter")
        await until(
            pilot,
            lambda: app.screen is view
            and any(vals.get("search_service") == "off" for _, vals in zero.sets),
        )
        await pilot.press("escape", "ctrl+d")

    drive(app, steps)


def test_tui_settings_dual_model_utilities_and_fake_schema_parity():
    import jsonschema
    from protocol import schema

    # Validate FakeZeroServer.utilities() against strict protocol/schema.json
    base_fake = FakeZeroServer([row("a", "here")], {"a": []})
    reply = base_fake.utilities()
    strict_schema = schema.strict(schema.build())
    validator = jsonschema.Draft202012Validator({
        "$defs": strict_schema["$defs"],
        "$ref": "#/$defs/model.utilities.reply",
    })
    validator.validate(reply)

    class DualModelServer(AttachmentFakeServer):
        def __init__(self):
            super().__init__([row("a", "here", model="server-a/m1")], {"a": []})
            self.utility_queries = []

        def settings(self):
            listed, err = super().settings()
            for item in listed:
                if item["name"] == "model":
                    item["value"] = "server-b/m2"
            return listed, err

        def utilities(self, model=None):
            self.utility_queries.append(model)
            if model == "server-a/m1":
                current = "svc_a"
                title = "Alpha Search"
            elif model == "server-b/m2":
                current = "svc_b"
                title = "Beta Search"
            else:
                current = None
                title = "None"
            base = super().utilities(model=model)
            base["capabilities"]["search_service"] = {
                "capability": "search",
                "implemented": True,
                "available": True,
                "auto_service": current,
                "services": (
                    [{
                        "name": current,
                        "title": title,
                        "label": title,
                        "keyless": False,
                        "available": True,
                    }]
                    if current else []
                ),
            }
            return base

    zero = DualModelServer()
    app = ZeroApp(zero, "/w", session="a", defaults={"modes": MODES})

    async def steps(pilot):
        await until(pilot, lambda: app.lists.sessions)
        await pilot.press(*"/settings", "enter")
        await until(pilot, lambda: isinstance(app.screen, SettingsView))
        view = app.screen
        await until(
            pilot,
            lambda: "server-a/m1" in view.utilities_by_model
            and "server-b/m2" in view.utilities_by_model,
        )
        session_row = next(
            r for r in view.rows
            if isinstance(r, SessionRow) and r.name == "search_service"
        )
        default_row = next(
            r for r in view.rows
            if not isinstance(r, SessionRow)
            and getattr(r, "name", None) == "search_service"
        )
        assert "Alpha Search" in view.shown_value(session_row)[0]
        assert "Beta Search" in view.shown_value(default_row)[0]
        await pilot.press("escape", "ctrl+d")

    drive(app, steps)
