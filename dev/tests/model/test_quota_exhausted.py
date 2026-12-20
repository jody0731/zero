"""Terminal quota errors through the SDK and the normal turn owners."""

import json

import httpx2
import pytest

from client.result import Result
from components.model import retry
from core import entries, replay, timeline
from core.hooks import Hook, Park
from core.llm import ModelHTTPError, is_quota_exhausted, quota_reset_hint
from server.main import build_runtime
from server.server import Server
from sessions.log import Log
from test_siwc import MODEL, PROVIDER, event_stream, install_account, make_kernel, use_kernel


@pytest.mark.parametrize("status, fields, code", [
    (402, {"type": "usage_limit_reached"}, "usage_limit_reached"),
    (429, {"code": "subscription_sharing_usage_limit_exceeded"},
     "subscription_sharing_usage_limit_exceeded"),
    (403, {"code": "usage_not_included"}, "usage_not_included"),
    (None, {"code": None, "rate_limit_reached_type": "workspace_member_usage_limit_reached"},
     "workspace_member_usage_limit_reached"),
])
def test_quota_stops_admitted_turn_and_survives_read_back(
    paths, tmp_path, monkeypatch, status, fields, code,
):
    answer_calls = []
    error = {**fields, "message": "Limited fixture-bearer", "resets_in_seconds": 91}

    def provider(request):
        if str(request.url) == PROVIDER.resource + "/models":
            return httpx2.Response(200, json={"models": []})
        assert str(request.url) == PROVIDER.resource + "/responses"
        answer_calls.append(json.loads(request.content))
        if status is not None:
            return httpx2.Response(status, json={"error": error})
        return event_stream(
            {"type": "response.output_text.delta", "delta": "Partial",
             "content_index": 0, "output_index": 0, "item_id": "msg_1"},
            {"type": "response.failed", "response": {"error": error}},
        )

    accounts = make_kernel(transport=httpx2.MockTransport(provider))
    use_kernel(monkeypatch, accounts)
    install_account(accounts)
    runtime = build_runtime(paths, model=MODEL, mcp_servers=None, limits={
        "model_retries": 3, "model_retry_seconds": 0,
        "fallback_model": "openai/prism-small",
    })
    try:
        zero = Server(runtime, paths)
        reply = zero.answer({"message": "session/submit", "text": "Answer this.",
                             "id": "quota", "source": "cli", "workspace": str(tmp_path)})
        sid = reply["session"]
        runtime.start()
        assert runtime.wait(timeout=3)
        records = zero.answer({"message": "session/read", "session": sid})["records"]
        assert runtime.store.session(sid)["state"] == "failed"
        assert len(answer_calls) == 1
        assert not any(record["entry"]["type"] in ("sessions/retry", "chat/assistant_reply")
                       for record in records)
        report = Result(sid, "quota")
        for record in records:
            report.add({"record": record})
        assert report.add({"settled": {}})
        assert report.exit_code() == 1
        body = report.as_json()
        assert body["outcome"] == "quota_exhausted"
        assert body["model_failure"]["next_action"] == "stop"
        assert body["model_failure"]["provider_code"] == code
        assert body["model_failure"]["reset_hint"] == "Resets in 91 seconds"
        assert "fixture-bearer" in repr(body)
        assert "Resets in 91 seconds" in body["detail"]
        assert records[-1]["entry"]["fields"]["model_failure"]["reset_hint"] == "Resets in 91 seconds"
        runtime.store.update_session(sid, state="idle", log_seq=0)
        runtime.rebuild_ahead()
        assert runtime.store.session(sid)["state"] == "failed"
    finally:
        runtime.stop()
        runtime.store.close()


def test_retry_after_and_transient_controls():
    error = ModelHTTPError(429, body={"error": {"type": "usage_not_included"}},
                           retry_after="52")
    assert is_quota_exhausted(error)
    assert quota_reset_hint(error) == "Retry after 52 seconds"
    assert retry.retry_delay(error, 0, 0.1) is None
    for code in ("rate_limit_exceeded", "subscription_sharing_usage_unavailable"):
        transient = ModelHTTPError(429, body={"error": {"type": code}}, retry_after="1")
        assert not is_quota_exhausted(transient)
        assert quota_reset_hint(transient) is None
        assert retry.retry_delay(transient, 0, 0.1) == 1


@pytest.mark.parametrize("restart", [False, True], ids=["live_reply", "recorded_reply"])
def test_parked_quota_keeps_the_stop_when_its_tool_result_cannot_be_saved(scripted, monkeypatch, restart):
    class AskBeforeTool(Hook):
        def approve(self, call):
            return Park("May I run this tool?")

    session, model = scripted([{"tools": [("wait", {"wait_seconds": 60})]}], fallback=[],
                              model_retries=3)
    session.hooks.hooks.insert(0, AskBeforeTool())
    assert session.run(session.open_turn("Wait.", inbox="turn")) == "waiting"
    pending = session.log.unfinished_turn()
    parked = timeline.parked_ask(pending, current_turn=True)
    report = {
        "provider_code": "usage_limit_reached", "reset_hint": "Resets in 91 seconds",
        "next_action": "stop",
    }
    if restart:
        session.write("answer", ask=parked.entry.id, inbox="reply", source="cli", text="Yes.",
                      waited=1.0, outcome="quota_exhausted", model_failure=report)
        session, resumed_model = scripted([], log=Log(session.log.path), fallback=[])

    writes = []

    append = session.log.append

    def fail_tool_write(kind, **fields):
        if kind != "tool":
            return append(kind, **fields)
        writes.append(fields.get("closed"))
        raise OSError("tool log is unavailable")

    monkeypatch.setattr(session.log, "append", fail_tool_write)
    if restart:
        assert session.run(session.resume(inbox="turn")) == "quota_exhausted"
        assert not resumed_model.calls
    else:
        assert session.end_parked_for_quota(
            pending, parked, report, reply_id="reply", source="cli", text="Yes.",
        ) == "quota_exhausted"
    records = Log(session.log.path).records()
    receipt, = [record.entry for record in records if timeline.is_consent_quota(record.entry)]
    end, = [record.entry for record in records if entries.has(record.entry, "turn_end")]
    assert receipt.get("inbox") == "reply" and receipt.get("model_failure") == report
    assert end.get("outcome") == "quota_exhausted" and end.get("model_failure") == report
    assert "Resets in 91 seconds" in end.get("detail")
    assert "OSError: tool log is unavailable" in end.get("error")
    result, = [entry for entry in replay.replay(records) if entries.has(entry, "tool_result")]
    assert result.get("closed") == "not_started"
    assert result.get("result") == "Not run: this turn reached its model quota."
    assert writes == ["not_started"]
    assert len(model.calls) == 1 and not session.scripted_fallback.calls
    assert not any(record.entry.type == "sessions/retry" for record in records)
