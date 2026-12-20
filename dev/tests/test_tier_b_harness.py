"""Offline proofs for the shared Tier B runner."""

import base64
import hashlib
import json
import os
from pathlib import Path
from threading import Event, Thread
from types import MappingProxyType, SimpleNamespace

import httpx2
import openai
import pytest
from cryptography.fernet import Fernet

from components.context.compaction import handoff_call
from components.model import servers
from components.model.apis import responses
from core import entries
from custody import CustodyError, CustodyStore
from dev.evalkit import tier_b
from operating_system.keyring import Keyring
from test_siwc import install_account, make_kernel


MINI = "openai/prism-small"
SIWC = "openai_chatgpt/prism"
USAGE = MappingProxyType({"prompt_tokens": 1000, "cached_tokens": 200,
                          "completion_tokens": 100, "reasoning_tokens": 25})


@pytest.fixture
def priced(paths):
    with (paths.home / "models.toml").open("a", encoding="utf-8") as out:
        out.write("""
[openai.models.prism-small]
context_window = 400000
price = [0.075, 0.75, 4.5]
[openai_chatgpt]
context_window = 1050000
""")


def usage_rows(path):
    return [json.loads(line) for line in (path / "usage-ledger.jsonl").read_text().splitlines()]


def test_pricing_resolves_canonical_billed_and_reference_rates(monkeypatch):
    seen = []

    def resolve(model, **options):
        seen.append((model, options))
        subscription = model == SIWC
        return SimpleNamespace(
            billing="subscription" if subscription else "api", name=model.split("/")[0],
            price=None if subscription or model == "unknown" else (1, 2, 4),
            reference_price=(1, 2, 8),
        ), "served"

    monkeypatch.setattr(servers, "resolve", resolve)
    assert tier_b.cost_usd(MINI, USAGE) == pytest.approx(0.0022)
    assert tier_b.cost_usd(SIWC, USAGE) == 0
    with pytest.raises(tier_b.UnknownPriceError, match="unknown"):
        tier_b.cost_usd("unknown", USAGE)
    assert seen == [(name, {"check_endpoint": False, "refresh": False}) for name in (MINI, SIWC, "unknown")]


def test_log_usage_tracks_switches_fallbacks_and_frozen_handoff_usage(paths, priced):
    def row(entry_type, **fields):
        return MappingProxyType({"entry": MappingProxyType({
            "type": entry_type, "fields": MappingProxyType(fields),
        })})

    usage = list(tier_b.logged_usage([
        row("sessions/header", model=MINI),
        row("chat/assistant_reply", **USAGE),
        row("sessions/switch_note", kind="switch", to=MappingProxyType({"model": SIWC})),
        row("context/compaction_handoff", handoff_call=USAGE),
        row("sessions/harness_note", kind="fallback", model_failure=MappingProxyType({"fallback": MINI})),
        row("context/compaction_handoff", handoff_call=USAGE),
        row("sessions/turn_end"),
        row("chat/assistant_reply", **USAGE),
    ]))
    assert [(row["model"], row["kind"]) for row in usage] == [
        (MINI, "reply"), (SIWC, "handoff"), (MINI, "handoff"), (SIWC, "reply"),
    ]
    assert usage[1]["cost_usd"] == usage[3]["cost_usd"] == 0
    assert usage[0]["cost_usd"] == usage[2]["cost_usd"] > 0
    assert [row["raw_tokens"] for row in usage] == [1100] * 4
    assert usage[1]["weighted_tokens"] != usage[1]["raw_tokens"]


@pytest.mark.usefixtures("lab_dir")
def test_ledger_persists_reservations_and_settles_once(paths, priced, tmp_path, monkeypatch):
    fsynced = []
    original_fsync = os.fsync

    def fsync(fd):
        fsynced.append(Path(f"/proc/self/fd/{fd}").readlink())
        original_fsync(fd)

    monkeypatch.setattr(os, "fsync", fsync)
    output = tmp_path / "ledger"
    with tier_b.TierBLedger(output, max_usd=0.05) as ledger:
        first = ledger.reserve(MINI, "responses", payload_bytes=5000, max_output_tokens=128)
        reserved, = usage_rows(output)
        assert reserved["status"] == "reserved" and reserved["reserved_usd"] > 0
        assert ledger.reserved_usd == reserved["reserved_usd"]
        assert fsynced
        fsynced.clear()
        ledger.settle(first, USAGE)
        row, = usage_rows(output)
        assert fsynced and row["status"] == "completed"
        assert row["input_tokens"] == 1000 and row["output_tokens"] == 100
        assert row["cached_tokens"] == 200 and row["reasoning_tokens"] == 25
        assert row["model"] == MINI and row["route"] == "responses"
        assert row["cost_usd"] == row["cumulative_usd"] == tier_b.cost_usd(MINI, USAGE)
        with pytest.raises(ValueError, match="settled"):
            ledger.settle(first, USAGE)
        retry = ledger.reserve(MINI, "responses", payload_bytes=100, max_output_tokens=128)
        ledger.settle(retry, status="aborted")
        assert ledger.spent_usd == row["cost_usd"] + usage_rows(output)[1]["reserved_usd"]
        assert usage_rows(output)[1]["cost_usd"] is None
        with pytest.raises(tier_b.BudgetExceeded):
            ledger.reserve(MINI, "responses", payload_bytes=1_000_000, max_output_tokens=128)
        free = ledger.reserve(SIWC, "subscription", payload_bytes=1_000_000, max_output_tokens=None)
        ledger.settle(free, USAGE)
    assert [row["status"] for row in usage_rows(output)] == ["completed", "aborted", "completed"]
    assert usage_rows(output)[2]["cost_usd"] == 0
    with pytest.raises(FileExistsError):
        with tier_b.TierBLedger(output, max_usd=0.05):
            pytest.fail("two runs owned one spend cap")


@pytest.mark.usefixtures("lab_dir")
def test_parallel_reservations_share_one_budget(paths, priced, tmp_path):
    reserved = Event()
    release = Event()
    with tier_b.TierBLedger(tmp_path / "ledger", max_usd=0.015) as ledger:
        def reserve():
            attempt = ledger.reserve(MINI, "responses", payload_bytes=10_000, max_output_tokens=128)
            reserved.set()
            assert release.wait(3)
            ledger.settle(attempt, status="failed")

        worker = Thread(target=reserve)
        worker.start()
        try:
            assert reserved.wait(3)
            with pytest.raises(tier_b.BudgetExceeded):
                ledger.reserve(MINI, "responses", payload_bytes=10_000, max_output_tokens=128)
        finally:
            release.set()
            worker.join(3)
        assert not worker.is_alive()
        assert len(ledger.rows) == 1 and ledger.rows[0]["status"] == "failed"


@pytest.mark.usefixtures("lab_dir")
def test_final_observer_enforces_the_cap_and_charges_transport_attempts(paths, priced, tmp_path):
    delivered = []
    outcome = ["fail", "success", "empty-usage", "abort"]

    def transport(request):
        body = json.loads(request.content)
        delivered.append(body)
        state = outcome.pop(0)
        if state == "fail":
            return httpx2.Response(500, json={"error": {"message": "retry"}})
        event = {"type": "response.completed", "response": {"status": "completed"}}
        if state == "success":
            event["response"]["usage"] = {"input_tokens": 30, "output_tokens": 10,
                                           "input_tokens_details": {"cached_tokens": 15},
                                           "output_tokens_details": {"reasoning_tokens": 8}}
        delta = {"type": "response.output_text.delta", "delta": "Test text"}
        return httpx2.Response(200, headers={"Content-Type": "text/event-stream"},
                               text=f"data: {json.dumps(delta)}\n\ndata: {json.dumps(event)}\n\n")

    with httpx2.Client(transport=httpx2.MockTransport(transport)) as http:
        client = openai.OpenAI(api_key="fixture-secret", http_client=http, max_retries=0)
        model = servers.Model(MINI, client, timeout=3)
        conversation = (entries.root("user_message", "user", text="Send a test."),)
        output = tmp_path / "ledger"
        with tier_b.TierBLedger(output, max_usd=0.05) as ledger, tier_b.WireBodyObserver(ledger=ledger) as wire:
            assert wire.observer_sentinel_self_test == "passed"
            with pytest.raises(openai.InternalServerError):
                model.call(conversation, [])
            session = SimpleNamespace(model=model, tool_schemas=lambda: [])
            prepared = model.prepare_request(conversation, [], max_output_tokens=256, tool_choice="none")
            assert handoff_call(session, conversation, 128, prepared=prepared).content
            assert model.call(conversation, []).content

            def abort(_):
                raise KeyboardInterrupt

            with pytest.raises(KeyboardInterrupt):
                model.call(conversation, [], on_delta=abort)
            with pytest.raises(tier_b.BudgetExceeded):
                model.call((entries.root("text", "user", text="x" * 1_000_000),), [])
            assert len(wire.requests) == len(delivered) == 4
        rows = usage_rows(output)
        assert [row["status"] for row in rows] == ["failed", "completed", "missing_usage", "aborted"]
        assert rows[1]["reasoning_tokens"] == 8 and rows[1]["output_tokens"] == 10
        assert {row["model"] for row in rows} == {MINI}
        assert {row["route"] for row in rows} == {model.server.history_route}
        assert delivered[1]["max_output_tokens"] == 128
        assert rows[0]["cost_usd"] is rows[2]["cost_usd"] is None


@pytest.mark.usefixtures("lab_dir")
def test_cancelled_reader_cannot_dispatch_after_the_observer_closes(paths, priced, tmp_path, monkeypatch):
    reading = Event()
    release = Event()
    ended = Event()
    original = responses.open_stream

    def delayed(*args, **kwargs):
        reading.set()
        try:
            assert release.wait(5)
            return original(*args, **kwargs)
        finally:
            ended.set()

    def check():
        assert reading.wait(3)
        raise KeyboardInterrupt

    delivered = []

    def transport(request):
        delivered.append(request)
        return httpx2.Response(500, json={})

    with httpx2.Client(transport=httpx2.MockTransport(transport)) as http:
        client = openai.OpenAI(api_key="fixture", http_client=http, max_retries=0)
        model = servers.Model(MINI, client, timeout=5)
        try:
            with tier_b.TierBLedger(tmp_path / "ledger") as ledger, tier_b.WireBodyObserver(ledger=ledger):
                monkeypatch.setattr(responses, "open_stream", delayed)
                with pytest.raises(KeyboardInterrupt):
                    model.call((entries.root("text", "user", text="stop early"),), [], check=check)
            assert not ledger.rows
        finally:
            release.set()
            assert ended.wait(3)
    assert not delivered


@pytest.mark.usefixtures("lab_dir")
def test_ledger_stops_dispatch_after_a_persistence_failure(paths, priced, tmp_path, monkeypatch):
    def fail(*_args, **_kwargs):
        raise OSError("synthetic disk failure")

    with tier_b.TierBLedger(tmp_path / "ledger") as ledger:
        attempt = ledger.reserve(MINI, "responses", payload_bytes=100, max_output_tokens=128)
        with monkeypatch.context() as patch:
            patch.setattr(tier_b.paths, "write_whole_inside", fail)
            with pytest.raises(OSError, match="disk failure"):
                ledger.settle(attempt, USAGE)
        with pytest.raises(RuntimeError, match="persist"):
            ledger.reserve(MINI, "responses", payload_bytes=100, max_output_tokens=128)
    assert usage_rows(tmp_path / "ledger")[0]["status"] == "reserved"


def test_sentinel_catches_a_bypassing_adapter_and_restores_hooks(monkeypatch):
    assert tier_b.WireBodyObserver().run_sentinel_self_test() == "passed"
    original = responses.stream_response

    def bypass(client, model, conversation, **options):
        return original(client, options["prepared_body"])

    monkeypatch.setattr(responses, "open_stream", bypass)
    with pytest.raises(AssertionError, match="responses"):
        with tier_b.WireBodyObserver():
            pytest.fail("the observer admitted work without capturing all paths")
    assert responses.stream_response is original


def test_secret_scan_checks_bodies_headers_and_only_skips_the_designated_slot(tmp_path):
    secret = 'fixture-"raw-secret'
    home = tmp_path / "home"
    slot = home / "custody" / "auth.local.json"
    slot.parent.mkdir(parents=True)
    slot.write_text(json.dumps({"secret": secret}))
    other_slot = tmp_path / "auth.local.json"
    other_slot.write_text(json.dumps({"unexpected": secret}))
    (tmp_path / "shortcut").symlink_to(slot)

    with tier_b.WireBodyObserver() as wire:
        with httpx2.Client(transport=httpx2.MockTransport(lambda request: httpx2.Response(
            200, headers={"Content-Type": "text/event-stream"}, text="data: [DONE]\n\n",
        ))) as http:
            client = openai.OpenAI(api_key="fixture", http_client=http, max_retries=0)
            responses.stream_response(client, {"model": "fixture", "input": secret}, extra_headers={
                "Authorization": "Bearer should-never-be-collected", "X-Probe": secret,
            }).close()
    request, = wire.requests
    assert request.headers["x-probe"] == secret
    assert not (request.headers.keys() & tier_b.AUTH_HEADERS)
    assert wire.count_secret_matches([secret], disk_roots=[tmp_path], disposable_home=home) == 3
    other_slot.unlink()
    assert wire.count_secret_matches([secret], disk_roots=[tmp_path], disposable_home=home) == 2
    assert wire.count_secret_matches(
        [secret], disk_roots=[tmp_path], disposable_home=home, argv=["zero", "--flag", secret],
    ) == 3
    assert tier_b.WireBodyObserver().count_secret_matches(
        [secret], disk_roots=[tmp_path], disposable_home=home, argv=[["zero", Path(secret)], b"ok"],
    ) == 1
    assert tier_b.WireBodyObserver().count_secret_matches([secret], disk_roots=[tmp_path], disposable_home=home) == 0


def test_wire_observer_captures_late_added_headers_and_redacts_auth_headers(monkeypatch):
    late_secret = "late-header-probe-value"

    def inject_late(request):
        request.headers["X-Late-Hook"] = late_secret
        request.headers["Authorization"] = "Bearer late-auth-must-be-redacted"
        request.headers["X-Api-Key"] = "late-api-key-must-be-redacted"

    with tier_b.WireBodyObserver() as wire:
        with httpx2.Client(
            transport=httpx2.MockTransport(lambda _request: httpx2.Response(
                200, headers={"Content-Type": "text/event-stream"}, text="data: [DONE]\n\n",
            )),
            event_hooks={"request": [inject_late]},
        ) as http:
            client = openai.OpenAI(
                api_key="fixture", http_client=http, max_retries=0,
                default_headers={"X-Sdk-Default": "sdk-value"},
            )
            responses.stream_response(client, {"model": "fixture", "input": []}).close()
    request, = wire.requests
    assert request.headers["x-late-hook"] == late_secret
    assert request.headers["x-sdk-default"] == "sdk-value"
    assert not (request.headers.keys() & tier_b.AUTH_HEADERS)
    assert wire.count_secret_matches([late_secret]) == 1

    # Verify sentinel self-test fails if transport-level header capture is bypassed.
    original_send = httpx2.Client._send_single_request
    monkeypatch.setattr(tier_b.WireBodyObserver, "_observe_transport_send", lambda _self, op: op)
    with pytest.raises(AssertionError, match="late-added header"):
        with tier_b.WireBodyObserver():
            pytest.fail("sentinel should reject missing transport-level header observation")
    assert httpx2.Client._send_single_request is original_send


def test_wire_observer_captures_late_mutated_json_body_for_replay_and_secret_scans(monkeypatch):
    late_secret = "late-body-secret-probe-value"

    def mutate_body(request):
        payload = json.loads(request.read())
        payload["input"][0]["id"] = "fc_late_injected"
        payload["late_metadata"] = {"leaked": late_secret}
        encoded = json.dumps(payload).encode("utf-8")
        request._content = encoded
        request.stream = httpx2.ByteStream(encoded)
        request.headers["content-length"] = str(len(encoded))

    prepared_body = {
        "model": "fixture",
        "store": False,
        "input": [
            {"type": "function_call", "call_id": "call_step2", "name": "run_command", "arguments": "{}"},
            {"type": "function_call_output", "call_id": "call_step2", "output": "ok"},
        ],
    }
    delivered = []

    def transport(request):
        delivered.append(json.loads(request.content))
        return httpx2.Response(
            200, headers={"Content-Type": "text/event-stream"}, text="data: [DONE]\n\n",
        )

    with tier_b.WireBodyObserver() as wire:
        with httpx2.Client(
            transport=httpx2.MockTransport(transport),
            event_hooks={"request": [mutate_body]},
        ) as http:
            client = openai.OpenAI(api_key="fixture", http_client=http, max_retries=0)
            responses.stream_response(client, prepared_body).close()

    request, = wire.requests
    assert request.body == delivered[0]
    assert request.body["input"][0]["id"] == "fc_late_injected"
    assert request.body["late_metadata"] == {"leaked": late_secret}
    with pytest.raises(AssertionError, match="top-level id"):
        tier_b.assert_followup_replays_call(request.body, "call_step2")
    assert wire.count_secret_matches([late_secret]) == 1

    # Verify sentinel self-test catches a header-only transport hook that keeps pre-SDK bodies.
    def headers_only_transport(self, operation):
        def send(http_client, req):
            if (slot := self._active_request.get()) is not None:
                container, index = slot
                existing = container[index]
                container[index] = tier_b.WireRequest(
                    existing.path, existing.body, tier_b._safe_headers(req.headers),
                )
            return operation(http_client, req)
        return send

    original_send = httpx2.Client._send_single_request
    monkeypatch.setattr(tier_b.WireBodyObserver, "_observe_transport_send", headers_only_transport)
    with pytest.raises(AssertionError, match="late-mutated body"):
        with tier_b.WireBodyObserver():
            pytest.fail("sentinel should reject transport observation that retains pre-SDK bodies")
    assert httpx2.Client._send_single_request is original_send


@pytest.mark.parametrize("mutation", ["enlarge_output_limit", "enlarge_body_bytes", "drop_output_limit"])
@pytest.mark.usefixtures("lab_dir")
def test_late_request_hook_enlarging_cost_beyond_cap_blocks_before_transport(paths, priced, tmp_path, mutation):
    delivered = []

    def mutate_request(request):
        payload = json.loads(request.read())
        if mutation == "enlarge_output_limit":
            payload["max_output_tokens"] = 100_000
        elif mutation == "enlarge_body_bytes":
            payload["late_padding"] = "x" * 200_000
        else:
            payload.pop("max_output_tokens", None)
        encoded = json.dumps(payload).encode("utf-8")
        request._content = encoded
        request.stream = httpx2.ByteStream(encoded)
        request.headers["content-length"] = str(len(encoded))

    def transport(request):
        delivered.append(json.loads(request.content))
        return httpx2.Response(200, headers={"Content-Type": "text/event-stream"}, text="data: [DONE]\n\n")

    output = tmp_path / f"ledger-{mutation}"
    conversation = (entries.root("user_message", "user", text="Send a short test."),)
    expected_error = ValueError if mutation == "drop_output_limit" else tier_b.BudgetExceeded

    with httpx2.Client(
        transport=httpx2.MockTransport(transport),
        event_hooks={"request": [mutate_request]},
    ) as http:
        client = openai.OpenAI(api_key="fixture-secret", http_client=http, max_retries=0)
        model = servers.Model(MINI, client, timeout=3)
        with (
            tier_b.TierBLedger(output, max_usd=0.02) as ledger,
            tier_b.WireBodyObserver(ledger=ledger, max_output_tokens=128),
        ):
            with pytest.raises(expected_error):
                model.call(conversation, [])

    assert delivered == []
    row, = usage_rows(output)
    assert row["status"] == "failed"
    assert 0 < row["reserved_usd"] <= 0.02
    assert row["cumulative_usd"] == pytest.approx(row["reserved_usd"])


@pytest.mark.usefixtures("lab_dir")
def test_late_request_hook_enlarging_cost_within_cap_updates_persisted_reservation_before_dispatch(
    paths, priced, tmp_path,
):
    delivered = []
    pre_dispatch_rows = []
    pre_dispatch_reserved = []
    finalized_sizes = []
    output = tmp_path / "ledger-revalidate"
    enlarged_limit = 4096

    def mutate_request(request):
        payload = json.loads(request.read())
        payload["max_output_tokens"] = enlarged_limit
        payload["late_context"] = "z" * 4096
        encoded = json.dumps(payload).encode("utf-8")
        finalized_sizes.append(len(encoded))
        request._content = encoded
        request.stream = httpx2.ByteStream(encoded)
        request.headers["content-length"] = str(len(encoded))

    price = tier_b.price_for(MINI)
    hit, miss, out_rate = price.rates
    conversation = (entries.root("user_message", "user", text="Send a short test."),)

    with tier_b.TierBLedger(output, max_usd=0.50) as ledger:
        def transport(request):
            # Inspect usage-ledger.jsonl and ledger state before any response bytes leave the mock server.
            pre_dispatch_rows.append(usage_rows(output))
            pre_dispatch_reserved.append(ledger.reserved_usd)
            delivered.append(json.loads(request.content))
            delta = {"type": "response.output_text.delta", "delta": "Revalidated"}
            event = {"type": "response.completed", "response": {"status": "completed"}}
            return httpx2.Response(
                200,
                headers={"Content-Type": "text/event-stream"},
                text=f"data: {json.dumps(delta)}\n\ndata: {json.dumps(event)}\n\n",
            )

        with httpx2.Client(
            transport=httpx2.MockTransport(transport),
            event_hooks={"request": [mutate_request]},
        ) as http:
            client = openai.OpenAI(api_key="fixture-secret", http_client=http, max_retries=0)
            model = servers.Model(MINI, client, timeout=3)
            prepared = model.prepare_request(conversation, [], max_output_tokens=128)
            initial_reserved = ((max(1, len(json.dumps(prepared.body).encode())) + 4096) * max(hit, miss)
                                + 128 * out_rate) / 1_000_000
            with tier_b.WireBodyObserver(ledger=ledger, max_output_tokens=128):
                reply = model.call(conversation, [], prepared=prepared)
                assert reply.content == "Revalidated"

    assert len(delivered) == 1
    assert delivered[0]["max_output_tokens"] == enlarged_limit
    expected_finalized = ((max(1, finalized_sizes[0]) + 4096) * max(hit, miss)
                          + max(128, enlarged_limit) * out_rate) / 1_000_000
    assert expected_finalized > initial_reserved
    reserved_row, = pre_dispatch_rows[0]
    assert reserved_row["status"] == "reserved"
    assert reserved_row["reserved_usd"] == pytest.approx(expected_finalized)
    assert pre_dispatch_reserved[0] == pytest.approx(expected_finalized)
    settled_row, = usage_rows(output)
    assert settled_row["status"] == "missing_usage"
    assert settled_row["reserved_usd"] == pytest.approx(expected_finalized)
    assert settled_row["cumulative_usd"] == pytest.approx(expected_finalized)


def test_followup_replay_verifier_checks_single_body_call_id_and_unsent_ids():
    valid_followup = {
        "store": False,
        "input": [
            {"type": "message", "role": "user", "content": "Run a tool."},
            {"type": "reasoning", "encrypted_content": "opaque"},
            {"type": "function_call", "call_id": "call_step2", "name": "run_command", "arguments": "{}"},
            {"type": "function_call_output", "call_id": "call_step2", "output": "ok"},
            {"type": "image_generation_call", "id": "ig_hosted_allowed"},
            {"type": "message", "role": "assistant", "content": [{"text": "Done", "id": "nested_allowed"}]},
        ],
    }
    tier_b.assert_followup_replays_call(valid_followup, "call_step2")

    # Pooled list of bodies must be rejected rather than checked across turns.
    with pytest.raises(AssertionError, match="JSON object"):
        tier_b.assert_followup_replays_call([valid_followup], "call_step2")

    with pytest.raises(AssertionError, match="store=False"):
        tier_b.assert_followup_replays_call({**valid_followup, "store": True}, "call_step2")

    with pytest.raises(AssertionError, match="call_other"):
        tier_b.assert_followup_replays_call(valid_followup, "call_other")

    # Any top-level id on message, reasoning, or function_call fails.
    for bad_item in (
        {"type": "message", "role": "assistant", "id": "msg_1", "content": "hi"},
        {"type": "reasoning", "id": "rs_1", "encrypted_content": "opaque"},
        {"type": "function_call", "id": "fc_1", "call_id": "call_step2", "name": "run_command"},
    ):
        body = {
            "store": False,
            "input": [
                bad_item,
                {"type": "function_call", "call_id": "call_step2", "name": "run_command", "arguments": "{}"},
            ],
        }
        with pytest.raises(AssertionError, match="top-level id"):
            tier_b.assert_followup_replays_call(body, "call_step2")


def test_replay_proof_requires_replayed_items_and_rejects_only_unsent_ids():
    user = {"type": "message", "role": "user", "content": "Hello"}
    hosted = {"type": "image_generation_call", "id": "ig_kept"}
    reply = {"type": "message", "role": "assistant", "content": [{"text": "Hello", "id": "nested"}]}
    thought = {"type": "reasoning", "encrypted_content": "opaque"}
    incomplete = {"type": "reasoning", "summary": [{"text": " \t"}]}
    for bodies in ([], [{"store": False, "input": [user, hosted, incomplete]}],
                   [{"store": True, "input": [reply]}]):
        with pytest.raises(AssertionError, match="replayed"):
            tier_b.assert_stateless_replay_clean(bodies)
    tier_b.assert_stateless_replay_clean([{"store": False, "input": [user, hosted, reply, thought]}])
    for item in (reply, thought, {"type": "function_call", "call_id": "call_local"}):
        with pytest.raises(AssertionError, match="top-level"):
            tier_b.assert_stateless_replay_clean([{"store": False, "input": [{**item, "id": "minted"}]}])


@pytest.mark.usefixtures("lab_dir")
def test_four_home_guard_compares_even_when_work_raises(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    for name in (".zero", ".zero-dev", ".one", ".one-dev"):
        (tmp_path / name).mkdir()
    ok_receipt = tmp_path / "receipts" / "ok.json"
    with tier_b.ProtectedHomesGuard(receipt_path=ok_receipt) as guard:
        assert len(guard.before) == 4
    assert all(row["unchanged"] for row in guard.results.values())
    saved_ok = json.loads(ok_receipt.read_text())
    assert saved_ok["unchanged"] is True
    assert saved_ok["unchanged_count"] == 4 and saved_ok["total_count"] == 4
    assert saved_ok["block_exception"] is None
    assert len(saved_ok["protected_homes"]) == 4

    # Receipt is still persisted atomically when the wrapped block raises without mutating homes.
    err_receipt = tmp_path / "receipts" / "block-error.json"
    with pytest.raises(ValueError, match="work failed cleanly"):
        with tier_b.ProtectedHomesGuard(receipt_path=err_receipt):
            raise ValueError("work failed cleanly")
    saved_err = json.loads(err_receipt.read_text())
    assert saved_err["unchanged"] is True
    assert saved_err["unchanged_count"] == 4 and saved_err["total_count"] == 4
    assert saved_err["block_exception"] == "ValueError"

    # Receipt is persisted showing drift even when work raises and mutates a protected home.
    drift_receipt = tmp_path / "receipts" / "drift.json"
    with pytest.raises(RuntimeError, match=r"\.one-dev.*added: drift"):
        with tier_b.ProtectedHomesGuard(receipt_path=drift_receipt):
            (tmp_path / ".one-dev" / "drift").touch()
            raise ValueError("work failed")
    saved_drift = json.loads(drift_receipt.read_text())
    assert saved_drift["unchanged"] is False
    assert saved_drift["unchanged_count"] == 3 and saved_drift["total_count"] == 4
    assert saved_drift["block_exception"] == "ValueError"
    assert any("added: drift" in entry for entry in saved_drift["differences"])

    # Receipt inside or directly targeting a protected home is refused before entering the block.
    with pytest.raises(ValueError, match="protected home"):
        with tier_b.ProtectedHomesGuard(receipt_path=tmp_path / ".zero" / "receipt.json"):
            pytest.fail("guard should refuse a receipt path inside a protected home")
    with pytest.raises(ValueError, match="protected home"):
        with tier_b.ProtectedHomesGuard(receipt_path=tmp_path / ".zero"):
            pytest.fail("guard should refuse a receipt path pointing directly at a protected home root")


@pytest.mark.usefixtures("lab_dir")
def test_static_seeding_only_copies_approved_keys_and_cleans_environment(tmp_path, monkeypatch):
    source = tmp_path / "source"
    source.mkdir(mode=0o700)
    original = CustodyStore(source / "custody")
    for provider in ("openai", "deepseek"):
        original.save("add", servers.credential_labels(provider, servers.catalog()[provider]["url"]),
                      {"api_key": f"synthetic-{provider}"})
    install_account(make_kernel(store=original))
    before = {path: path.read_bytes() for path in original.directory.iterdir() if path.is_file()}
    monkeypatch.setenv("ZERO_CUSTODY_DIR", str(original.directory))
    monkeypatch.setenv("OPENAI_API_KEY", "ambient-key")
    home = tmp_path / "disposable"
    environment, secrets = tier_b.seed_disposable_custody(source, home, providers=["openai"])
    assert tier_b.paths.check_home(home)
    tier_b.paths.Paths(home).make()
    assert secrets == ["synthetic-openai"]
    assert {path: path.read_bytes() for path in original.directory.iterdir() if path.is_file()} == before
    store = CustodyStore(home / "custody")
    assert store.registry()["file_format"] == 3 and store.storage_backend() == "local_file"
    assert set(store.entries()) == {"model:openai"}
    assert store.get_secret("model:openai") == {"api_key": "synthetic-openai"}
    assert not (home / "keys.toml").exists()
    assert (home / "custody").stat().st_mode & 0o777 == 0o700
    assert (home / "custody" / "auth.local.json").stat().st_mode & 0o777 == 0o600
    assert environment["ZERO_HOME"] == str(home)
    assert environment["ZERO_CUSTODY_BACKEND"] == "local_file"
    assert not environment.keys() & {"ZERO_CUSTODY_DIR", "OPENAI_API_KEY"}
    assert os.environ["ZERO_CUSTODY_DIR"] == str(original.directory)
    with pytest.raises(FileExistsError):
        tier_b.seed_disposable_custody(source, home, providers=["openai"])


@pytest.mark.parametrize("source_kind", ["legacy", "custody", "sealed-legacy", "sealed-custody"])
@pytest.mark.parametrize("remaining_seconds", [121, 120, -1, None])
def test_siwc_expiry_projects_only_a_fresh_access_token(tmp_path, monkeypatch, source_kind, remaining_seconds):
    now = 1_800_000_000
    monkeypatch.setattr(tier_b.time, "time", lambda: now)
    expiry = None if remaining_seconds is None else now + remaining_seconds
    payload = base64.urlsafe_b64encode(json.dumps({"exp": expiry}).encode()).decode().rstrip("=")
    access = f"eyJhbGciOiJub25lIn0.{payload}.test"
    source = tmp_path / "source"
    source.mkdir(mode=0o700)
    key = Fernet.generate_key()
    directory = source / "custody"
    if source_kind.startswith("sealed-"):
        binding = directory if source_kind.endswith("custody") else source
        service = "zero-auth-custody" if source_kind.endswith("custody") else "zero-siwc"

        def get_key(keyring):
            assert keyring.service == service
            assert keyring.account == hashlib.sha256(str(binding).encode()).hexdigest()
            return key

        monkeypatch.setattr(Keyring, "get", get_key)
    if source_kind.endswith("custody"):
        keyring = Keyring(directory, "zero-auth-custody") if source_kind.startswith("sealed-") else None
        install_account(make_kernel(store=CustodyStore(directory, keyring=keyring)), bearer=access)
    else:
        credentials = {"access_token": access, "refresh_token": "never-project-this"}
        if source_kind.startswith("sealed-"):
            credentials = Fernet(key).encrypt(json.dumps(credentials).encode()).decode()
        (source / "siwc.json").write_text(json.dumps({
            "active_registration_id": "current", "registrations": {"current": {"credentials": credentials}},
        }))
    before = {path: path.read_bytes() for path in source.rglob("*") if path.is_file()}
    result = tier_b.inspect_siwc_access_token_expiry(source)
    assert result.expires_at == expiry
    assert result.has_refresh is False
    assert result.access_token == (access if remaining_seconds == 121 else None)
    assert access not in repr(result) and "never-project-this" not in repr(result)
    assert {path: path.read_bytes() for path in source.rglob("*") if path.is_file()} == before


def _write_v1_custody(directory, *, backend, api_keys, keyring_key=None):
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    entries_table = {}
    slots = {}
    now = "2026-12-06T09:00:00-05:00"
    for index, (provider, secret) in enumerate(api_keys.items(), start=1):
        slot_id = f"{index:032x}"
        labels = servers.credential_labels(provider, servers.catalog()[provider]["url"])
        entries_table[labels["ref_id"]] = {
            **labels, "slot_id": slot_id, "revision": 1, "created_at": now, "updated_at": now,
        }
        slots[slot_id] = {"api_key": secret}
    service_slot = f"{99:032x}"
    entries_table["vault:github"] = {
        "ref_id": "vault:github", "owner": "vault", "kind": "service_secret",
        "label": "GitHub token", "target": "github", "url": "https://api.github.com",
        "sites": ["api.github.com"], "username": "", "description": "Non-model secret",
        "parts": ["token"], "slot_id": service_slot, "revision": 1, "created_at": now, "updated_at": now,
    }
    slots[service_slot] = {"token": "ignored-non-model-secret"}
    registry = {
        "file_format": 1, "storage_backend": backend, "entries": entries_table, "receipts": {},
    }
    auth_path = directory / "auth.json"
    auth_path.write_text(json.dumps(registry))
    auth_path.chmod(0o600)
    raw_slots = json.dumps({"file_format": 1, "slots": slots}).encode("ascii")
    if backend == "keyring":
        secret_path = directory / "auth.sealed"
        secret_path.write_bytes(Fernet(keyring_key).encrypt(raw_slots))
    else:
        secret_path = directory / "auth.local.json"
        secret_path.write_bytes(raw_slots)
    secret_path.chmod(0o600)


@pytest.mark.parametrize("file_format, backend", [
    (1, "local_file"),
    (1, "keyring"),
    (3, "local_file"),
    (3, "keyring"),
])
@pytest.mark.usefixtures("lab_dir")
def test_static_keys_and_seeding_read_v1_and_v3_custody_readonly(tmp_path, monkeypatch, file_format, backend):
    fingerprint_home = tier_b._protected_homes().fingerprint_home
    source = tmp_path / "source"
    source.mkdir(mode=0o700)
    directory = source / "custody"
    keyring_key = Fernet.generate_key()
    if backend == "keyring":
        def get_key(keyring):
            assert keyring.service == "zero-auth-custody"
            assert keyring.account == hashlib.sha256(str(directory.resolve()).encode()).hexdigest()
            return keyring_key

        monkeypatch.setattr(Keyring, "get", get_key)
    api_keys = {"openai": "synthetic-openai", "deepseek": "synthetic-deepseek"}
    if file_format == 1:
        _write_v1_custody(directory, backend=backend, api_keys=api_keys, keyring_key=keyring_key)
    else:
        keyring = Keyring(directory, "zero-auth-custody") if backend == "keyring" else None
        store = CustodyStore(directory, keyring=keyring)
        for provider, secret in api_keys.items():
            store.save("add", servers.credential_labels(provider, servers.catalog()[provider]["url"]),
                       {"api_key": secret})
        install_account(make_kernel(store=store))
        # Remove the writer lock file to prove read-only Tier B paths never recreate it.
        (directory / "custody.lock").unlink(missing_ok=True)
    assert not (directory / "custody.lock").exists()
    before = fingerprint_home(source)

    filtered = tier_b.read_static_api_keys(source, providers=["openai"])
    assert filtered == {
        "openai": {"url": servers.catalog()["openai"]["url"], "api_key": "synthetic-openai"},
    }
    all_keys = tier_b.read_static_api_keys(directory)
    assert set(all_keys) == {"openai", "deepseek"}
    assert all_keys["deepseek"]["api_key"] == "synthetic-deepseek"

    disposable = tmp_path / "disposable"
    environment, secrets = tier_b.seed_disposable_custody(source, disposable, providers=["openai"])
    assert secrets == ["synthetic-openai"]
    assert environment["ZERO_HOME"] == str(disposable)
    assert environment["ZERO_CUSTODY_BACKEND"] == "local_file"
    seeded = CustodyStore(disposable / "custody")
    assert seeded.registry()["file_format"] == 3 and seeded.storage_backend() == "local_file"
    assert set(seeded.entries()) == {"model:openai"}
    assert seeded.get_secret("model:openai") == {"api_key": "synthetic-openai"}
    assert not (directory / "custody.lock").exists()
    assert fingerprint_home(source) == before


@pytest.mark.usefixtures("lab_dir")
def test_v1_custody_rejects_mismatched_slot_file_format(tmp_path):
    fingerprint_home = tier_b._protected_homes().fingerprint_home
    source = tmp_path / "source"
    source.mkdir(mode=0o700)
    directory = source / "custody"
    _write_v1_custody(directory, backend="local_file", api_keys={"openai": "synthetic-openai"})
    slot_path = directory / "auth.local.json"
    bad_slots = json.loads(slot_path.read_text())
    bad_slots["file_format"] = 2
    slot_path.write_text(json.dumps(bad_slots))
    before = fingerprint_home(source)
    with pytest.raises(CustodyError, match="unsupported format"):
        tier_b.read_static_api_keys(source, providers=["openai"])
    assert fingerprint_home(source) == before


@pytest.mark.usefixtures("lab_dir")
def test_siwc_expiry_falls_through_on_v1_custody_and_guards_legacy_records(tmp_path, monkeypatch):
    fingerprint_home = tier_b._protected_homes().fingerprint_home
    now = 1_800_000_000
    monkeypatch.setattr(tier_b.time, "time", lambda: now)
    expiry = now + 300
    payload = base64.urlsafe_b64encode(json.dumps({"exp": expiry}).encode()).decode().rstrip("=")
    access = f"eyJhbGciOiJub25lIn0.{payload}.test"
    source = tmp_path / "mixed-home"
    source.mkdir(mode=0o700)
    _write_v1_custody(source / "custody", backend="local_file", api_keys={"openai": "synthetic-openai"})
    siwc_path = source / "siwc.json"
    siwc_path.write_text(json.dumps({
        "active_registration_id": "current",
        "registrations": {
            "current": {
                "scopes": ["openid", "email", "resource.invoke", "chatgpt.tokens.use.direct"],
                "credentials": {"access_token": access, "refresh_token": "never-project-refresh"},
            },
        },
    }))
    before = fingerprint_home(source)
    result = tier_b.inspect_siwc_access_token_expiry(source)
    assert result.expires_at == expiry
    assert result.access_token == access
    assert result.has_refresh is False
    assert access not in repr(result) and "never-project-refresh" not in repr(result)
    assert not (source / "custody" / "custody.lock").exists()
    assert fingerprint_home(source) == before

    rejected_payloads = [
        {
            "active_registration_id": "current",
            "registrations": {
                "current": {
                    "scopes": ["openid", "email", "profile"],
                    "credentials": {"access_token": access, "refresh_token": "never-project-refresh"},
                },
            },
        },
        {
            "active_registration_id": "current",
            "registrations": {
                "current": {
                    "scopes": ["openid", "resource.invoke"],
                    "credentials": {"access_token": access},
                },
            },
        },
        {"active_registration_id": None, "registrations": {"current": {"credentials": {"access_token": access}}}},
        {"active_registration_id": "current", "registrations": None},
        {"active_registration_id": "current", "registrations": {"current": None}},
        {
            "active_registration_id": "current",
            "registrations": {"current": {"scopes": None, "credentials": {"access_token": access}}},
        },
    ]
    for data in rejected_payloads:
        siwc_path.write_text(json.dumps(data))
        case_before = fingerprint_home(source)
        assert tier_b.inspect_siwc_access_token_expiry(source) == tier_b.SiwcAccessToken()
        assert fingerprint_home(source) == case_before

    # Verify v2 custody SIWC inspection also never recreates an absent custody.lock.
    v2_source = tmp_path / "v2-home"
    v2_source.mkdir(mode=0o700)
    v2_store = CustodyStore(v2_source / "custody")
    install_account(make_kernel(store=v2_store), bearer=access)
    (v2_source / "custody" / "custody.lock").unlink(missing_ok=True)
    assert not (v2_source / "custody" / "custody.lock").exists()
    v2_before = fingerprint_home(v2_source)
    v2_result = tier_b.inspect_siwc_access_token_expiry(v2_source)
    assert v2_result.expires_at == expiry
    assert v2_result.access_token == access
    assert v2_result.has_refresh is False
    assert not (v2_source / "custody" / "custody.lock").exists()
    assert fingerprint_home(v2_source) == v2_before
