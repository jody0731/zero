"""Model windows through the directory, connection and session entry points."""

import threading
import time
import tomllib
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO

import pytest
from fake_server import FakeServer
from openai import APIConnectionError
from httpx2 import Request

import assembly
import paths
from core import entries
from core.replay import boundary_summary, replay
from components.context import compaction, room
from dev.evalkit.scripted import ScriptedModel
from components.model import directory, features, servers
from components.model.service import ModelService
from model_key_fixture import NEW_KEY, context_picker_fixture


def test_openai_retains_exact_two_directory_limits_offline(discovered):
    server, served_name = servers.resolve("openai/prism")
    assert served_name == "prism"
    assert (server.context_window, server.max_input_tokens,
            server.max_output_tokens) == (1_050_000, 922_000, 128_000)


def test_directory_preserves_two_models_effective_limits():
    with FakeServer(models=["short", "long"],
                    windows={"short": 32_768, "long": 131_072}) as endpoint:
        paths.models_file().write_text(f'[mine]\nurl = "{endpoint.url}"\n')
        reply = ModelService().models_message({"server": "mine"})
        assert reply["servers"][0]["models"] == ["mine/short", "mine/long"]
        assert reply["servers"][0]["model_limits"] == {
            "mine/short": {"context_window": 32_768},
            "mine/long": {"context_window": 131_072},
        }
        assert servers.resolve("mine/short")[0].context_window == 32_768
        assert servers.resolve("mine/long")[0].context_window == 131_072
        assert [request[0] for request in endpoint.seen] == ["/v1/models"]


def test_roster_combines_reported_and_saved_limits(monkeypatch):
    with context_picker_fixture(monkeypatch) as (_, local):
        service = ModelService()
        reply = service.set_key_message({"name": "openai", "key": NEW_KEY})
        cloud = reply["directory"]
        assert cloud["models"] == [
            "openai/prism", "openai/prism-small", "openai/unknown-preview",
        ]
        assert cloud["model_limits"] == {
            "openai/prism": {
                "context_window": 1_050_000, "max_input_tokens": 922_000,
                "max_output_tokens": 128_000,
            },
            "openai/prism-small": {
                "context_window": 400_000, "max_input_tokens": 272_000,
                "max_output_tokens": 128_000,
            },
        }
        query = {"server": "mine", "cached": True}
        listed = service.models_message(query)["servers"][0]
        assert listed["models"] == ["mine/starter", "mine/unknown"]
        assert listed["model_limits"] == {"mine/starter": {"context_window": 65_536}}
        assert service.set_window_message({
            "model": "mine/unknown", "url": local.url, "context_window": 32_768,
        })["ok"]
        listed = service.models_message(query)["servers"][0]
        assert listed["model_limits"]["mine/unknown"] == {"context_window": 32_768}
        assert [path for path, _, _ in local.seen] == ["/v1/models"]


def test_custom_endpoint_does_not_inherit_known_name():
    with FakeServer(models=["prism-small"]) as endpoint:
        paths.models_file().write_text(f'[openai]\nurl = "{endpoint.url}"\n')
        with pytest.raises(servers.ModelServerError, match="no context window"):
            servers.resolve("openai/prism-small")


def test_first_manual_window_is_not_shared_and_survives_reopening():
    with FakeServer(models=["short", "long"]) as endpoint:
        request = {"name": "mine", "url": endpoint.url, "model": "short",
                   "context_window": 32_768}
        assert ModelService().connect_message(request)["ok"]
        saved = tomllib.loads(paths.models_file().read_text())["mine"]
        assert "context_window" not in saved
        servers.CACHE.clear()
        assert servers.resolve("mine/short")[0].context_window == 32_768
        with pytest.raises(servers.ModelServerError, match="no context window"):
            servers.resolve("mine/long")
        configured = saved["context_windows"][endpoint.url]["short"]
        assert configured == 32_768
        text = paths.models_file().read_text()
        old_line = f'url = "{endpoint.url}"'
        paths.models_file().write_text(text.replace(old_line, 'url = "http://box/v1"'))
        with pytest.raises(servers.ModelServerError, match="no context window"):
            servers.resolve("mine/short")
        paths.models_file().write_text(text)
        assert servers.resolve("mine/short")[0].context_window == configured


@pytest.mark.parametrize("saved", [16_384, 65_536])
def test_legacy_window_and_smaller_live_window_stay_binding(saved):
    with FakeServer(models=["local"], model_metadata=lambda *_: {
        "owned_by": "llamacpp", "context_length": 262_144, "meta": {"n_ctx": 32_768},
    }) as endpoint:
        text = f'[mine]\nurl = "{endpoint.url}"\ncontext_window = {saved}\n'
        paths.models_file().write_text(text)
        assert ModelService().models_message({"server": "mine"})["ok"]
        assert servers.resolve("mine/local")[0].context_window == min(saved, 32_768)
        assert paths.models_file().read_text() == text


def test_unavailable_directory_is_throttled_on_new_sessions():
    with FakeServer(unlisted=True) as endpoint:
        paths.models_file().write_text(
            f'[mine]\nurl = "{endpoint.url}"\ncontext_window = 65536\n',
        )
        for model in ("one", "two", "three"):
            server, _ = servers.resolve(f"mine/{model}", check_endpoint=True)
            assert server.context_window == 65_536
        assert [path for path, _, _ in endpoint.seen] == ["/v1/models"]

        [row] = ModelService().models_message({"server": "mine"})["servers"]
        assert row["models"] == [] and "HTTP 404" in row["error"]
        assert [path for path, _, _ in endpoint.seen] == ["/v1/models"] * 2


def test_router_unload_invalidates_its_previous_effective_window():
    loaded = 131_072

    def metadata(*_):
        return {"owned_by": "llamacpp", "context_length": 262_144,
                "meta": {"n_ctx": loaded} if loaded else {}}

    with FakeServer(models=["local"], model_metadata=metadata) as endpoint:
        paths.models_file().write_text(f'[mine]\nurl = "{endpoint.url}"\n')
        service = ModelService()
        assert service.models_message({"server": "mine"})["ok"]
        assert servers.resolve("mine/local")[0].context_window == 131_072
        loaded = None
        assert service.models_message({"server": "mine"})["ok"]
        directory._saved_reports.clear()
        with pytest.raises(servers.ModelServerError, match="no context window"):
            servers.resolve("mine/local")
        loaded = 32_768
        assert service.models_message({"server": "mine"})["ok"]
        assert servers.resolve("mine/local")[0].context_window == 32_768


def test_openai_cached_limits_and_unknowns_are_exact(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", NEW_KEY)
    url = servers.catalog()["openai"]["url"]
    directory.listing(url, NEW_KEY, server="openai", fetch=lambda _: [
        {"id": "full", "context_window": 12345, "max_input_tokens": 12300},
        {"id": "unreported", "context_window": None},
    ])
    directory._saved_reports.clear()
    assert servers.resolve("openai/full")[0].context_window == 12345
    for typed in ("full-extra", "unreported", "Full"):
        with pytest.raises(servers.ModelServerError, match="no context window"):
            servers.resolve("openai/" + typed)


def make_session(tmp_path, name, model, **options):
    return assembly.make_session(
        name, tmp_path / "sessions", client=model, workspace=tmp_path,
        mode="full",
        limits={"model_retries": 0, "model_retry_seconds": 0,
                **options.pop("limits", {})},
        **options,
    )


def test_sol_compacts_a_950k_prompt_before_inference(discovered, tmp_path):
    provider = ScriptedModel([
        {"content": "First answer.", "prompt_tokens": 740_000},
        {"content": "Earlier work summarized."},
        {"content": "Final answer.", "prompt_tokens": 220_000},
    ])
    session = make_session(tmp_path, "openai/prism", provider)
    session.run_turn("x" * 725_000)
    newest = "Keep this whole " + "y" * 210_000
    session.run_turn(newest)
    [compact] = [r.entry for r in session.log.branch()
                 if entries.has(r.entry, "compaction_handoff")]
    assert 950_000 <= compact.get("tokens_before") < 951_000
    assert provider.calls[1][-1]["content"].startswith('<notice from="compaction">')
    assert provider.options[1]["max_output_tokens"] == 8_000
    assert provider.options[2]["max_output_tokens"] == 128_000
    assert len(provider.calls) == 3
    for index, call in enumerate(provider.calls):
        contains_newest = any(m.get("content", "").startswith(newest) for m in call)
        assert contains_newest == (index == 2)
    assert session.log.branch()[-1].entry.get("outcome") == "answered"


def test_low_compaction_setting_and_maximum_output_both_apply(discovered, tmp_path):
    provider = ScriptedModel([
        {"content": "First answer.", "prompt_tokens": 26_000},
        {"content": "Earlier work summarized."},
        {"content": "Final answer."},
    ])
    paths.models_file().write_text(
        '[openai.models."prism"]\nmax_output_tokens = 128\n',
    )
    session = make_session(tmp_path, "openai/prism", provider,
                           limits={"compact_at_tokens": 30_000})
    session.run_turn("x" * 9_000)
    session.run_turn("y" * 5_000)
    [compact] = [r.entry for r in session.log.branch()
                 if entries.has(r.entry, "compaction_handoff")]
    assert compact.get("line") == 30_000
    assert [option["max_output_tokens"] for option in provider.options] == [128] * 3


@pytest.mark.parametrize("model", ["openai/prism", "mine/local"])
def test_prepared_reply_fits_a_lower_verified_or_manual_window(discovered, tmp_path, model):
    url = "http://local.invalid/v1"
    paths.models_file().write_text(
        '[openai]\ncontext_window = 60000\n'
        f'[mine]\nurl = "{url}"\n'
        'api = "chat_completions"\n'
        f'[mine.context_windows]\n"{url}" = {{ local = 60000 }}\n',
    )
    provider = ScriptedModel([{"content": "A short reply."}])
    session = make_session(tmp_path, model, provider)
    session.run_turn("a" * 35_000)
    cap_field = ("max_output_tokens" if model.startswith("openai/")
                 else "max_completion_tokens")
    cap = provider.options[0][cap_field]
    # Count the logical model messages. The Responses envelope also names
    # each item type.
    taken = room.measure((), session.entries[:-1], session.tool_schemas()).tokens
    assert taken + cap == 60_000
    session.run_turn("b" * 62_000)
    assert len(provider.calls) == 1
    last = session.log.branch()[-1].entry
    assert "60,000-token total context window" in last.get("detail")


def test_blank_round_handoff_uses_the_selected_output_limit(discovered, tmp_path):
    paths.models_file().write_text(
        '[openai.models."prism"]\nmax_output_tokens = 256\n',
    )
    provider = ScriptedModel([{"content": "First answer."},
                             {"content": "A round handoff."}])
    session = make_session(tmp_path, "openai/prism", provider)
    session.run_turn("Keep a note.")
    session.compact("round", fresh=True)
    last = session.log.branch()[-1]
    assert boundary_summary(last.entry) == "A round handoff."
    assert last.entry.get("fresh") is True
    assert provider.calls[1][-1]["content"] == compaction.fresh_instructions()
    assert provider.options[1]["max_output_tokens"] == 256


def test_fallback_admits_again_on_the_smaller_endpoint(discovered, tmp_path):
    main = ScriptedModel([
        {"content": "First answer.", "prompt_tokens": 74_000},
        {"raise": APIConnectionError(request=Request("POST", "http://large.invalid"))},
    ])
    fallback = ScriptedModel([
        {"content": "Earlier work summarized."}, {"content": "Fallback answered."},
    ])
    with FakeServer(models=["m"], windows={"m": 131_072},
                    model_metadata=lambda *_: {
                        "max_input_tokens": 100_000, "max_output_tokens": 2_048,
                    }) as endpoint:
        paths.models_file().write_text(f'[mine]\nurl = "{endpoint.url}"\n')
        assert ModelService().models_message({"server": "mine"})["ok"]
        session = make_session(tmp_path, "openai/prism", main,
                               fallback_model="mine/m", fallback_client=fallback)
        session.run_turn("a" * 70_000)
        newest = "b" * 38_000
        session.run_turn(newest)
    assert fallback.calls[0][-1]["content"].startswith('<notice from="compaction">')
    assert any(m.get("content", "").startswith(newest) for m in fallback.calls[1])
    assert all(option["max_output_tokens"] == 2_048 for option in fallback.options)
    assert session.log.branch()[-1].entry.get("outcome") == "answered"


def test_oversized_handoff_preserves_history_and_recovers_on_large_model(discovered, tmp_path):
    paths.models_file().write_text(
        '[large]\nurl = "http://large.invalid/v1"\ncontext_window = 2000000\n'
        'max_input_tokens = 1800000\nmax_output_tokens = 8000\n',
    )
    provider = ScriptedModel([{"content": "First answer."}])
    session = make_session(tmp_path, "large/synthetic", provider)
    original = "Do not lose this. " + "a" * 930_000
    session.run_turn(original)
    small = ScriptedModel([])
    switched = make_session(tmp_path, "openai/prism", small, log=session.log)
    switched.rebuild_system("model")
    switched.run_turn("Keep the newest request, too.")
    assert small.calls == []
    records = switched.log.branch()
    [failed] = [r for r in records if entries.has(r.entry, "compaction_failed")]
    assert "The compaction handoff" in failed.entry.get("error")
    assert "922,000-token input limit" in failed.entry.get("error")
    assert "Switch to a model with more room" in records[-1].entry.get("detail")
    first_user = next(r.entry for r in records if entries.has(r.entry, "user_message"))
    assert entries.text(first_user) == original
    assert replay(records) == switched.entries

    larger = ScriptedModel([{"content": "Earlier work summarized."},
                            {"content": "Recovered conversation."}])
    restored = make_session(tmp_path, "large/synthetic", larger, log=switched.log)
    restored.rebuild_system("model")
    restored.hooks.notify("compaction_asked", restored, "user")
    restored.run_turn("Carry on.")
    assert any(entries.has(r.entry, "compaction_handoff")
               for r in restored.log.branch())
    assert restored.log.branch()[-1].entry.get("outcome") == "answered"
    assert larger.calls[0][-1]["content"].startswith('<notice from="compaction">')
    assert any(m.get("content", "").startswith(original) for m in larger.calls[0])


def test_single_oversized_newest_step_sends_no_inference(discovered, tmp_path):
    provider = ScriptedModel([])
    session = make_session(tmp_path, "openai/prism", provider)
    session.run_turn("n" * 950_000)
    assert provider.calls == []
    last = session.log.branch()[-1]
    assert "922,000-token input limit" in last.entry.get("detail")
    assert last.entry.get("outcome") == "failed"


def test_open_session_applies_a_new_smaller_deployed_window(tmp_path):
    with FakeServer(models=["m"], windows={"m": 131_072}) as endpoint:
        paths.models_file().write_text(
            f'[mine]\nurl = "{endpoint.url}"\ncontext_window = 131072\n',
        )
        service = ModelService()
        assert service.models_message({"server": "mine"})["ok"]
        model = ScriptedModel([{"content": "First reply."}])
        session = make_session(tmp_path, "mine/m", model)
        session.run_turn("First request.")
        endpoint.windows["m"] = 32_768
        assert service.models_message({"server": "mine"})["ok"]
        session.run_turn("b" * 40_000)
        assert len(model.calls) == 1
        last = session.log.branch()[-1].entry
        assert "32,768-token total context window" in last.get("detail")


def test_idle_compaction_uses_a_new_smaller_deployed_window(tmp_path):
    with FakeServer(models=["m"], windows={"m": 131_072}) as endpoint:
        paths.models_file().write_text(f'[mine]\nurl = "{endpoint.url}"\n')
        service = ModelService()
        assert service.models_message({"server": "mine"})["ok"]
        model = ScriptedModel([
            {"content": "First reply."}, {"content": "Second reply."},
        ])
        session = make_session(tmp_path, "mine/m", model)
        session.run_turn("a" * 40_000)
        session.run_turn("Short follow-up.")
        endpoint.windows["m"] = 32_768
        assert service.models_message({"server": "mine"})["ok"]
        session.compact("user")
        assert len(model.calls) == 2
        last = session.log.branch()[-1]
        assert entries.has(last.entry, "compaction_failed")
        assert "32,768-token total context window" in last.entry.get("error")


def test_model_window_sources_cap_reset_and_live_refresh(discovered, tmp_path):
    with FakeServer(models=["known", "unknown"], windows={"known": 65_536}) as endpoint:
        paths.models_file().write_text(f'[mine]\nurl = "{endpoint.url}"\n')
        service = ModelService()
        assert service.models_message({"server": "mine"})["ok"]

        # 1. Endpoint-reported source.
        w_ep = service.window_message({"model": "mine/known"})
        assert w_ep["ok"] and w_ep["source"] == "endpoint"
        assert w_ep["context_window"] == 65_536
        assert w_ep["automatic_window"] == 65_536

        # 2. The same source for a cached canonical directory.
        w_cat = service.window_message({"model": "openai/prism"})
        assert w_cat["ok"] and w_cat["source"] == "endpoint"
        assert w_cat["context_window"] == 1_050_000
        assert w_cat["automatic_window"] == 1_050_000

        # 3. Unknown source.
        w_unk = service.window_message({"model": "mine/unknown"})
        assert w_unk["ok"] and w_unk["source"] == "unknown"
        assert w_unk["context_window"] is None
        assert w_unk["automatic_window"] is None

        # 4. Reject cap > verified automatic window.
        too_big = service.set_window_message({
            "model": "mine/known", "url": endpoint.url, "context_window": 100_000,
        })
        assert not too_big["ok"] and "65,536" in too_big["error"]

        # 5. Live open session picks up set_window edits and null reset!
        model = ScriptedModel([{"content": "Reply 1."}, {"content": "Reply 2."}])
        session = make_session(tmp_path, "mine/known", model)
        session.run_turn("First turn.")
        assert service.set_window_message({
            "model": "mine/known", "url": endpoint.url, "context_window": 24_000,
        })["ok"]
        w_saved = service.window_message({"model": "mine/known"})
        assert w_saved["source"] == "saved"
        assert w_saved["context_window"] == 24_000
        assert w_saved["automatic_window"] == 65_536
        session.run_turn("x" * 30_000)
        assert len(model.calls) == 1
        assert "24,000-token total context window" in (
            session.log.branch()[-1].entry.get("detail")
        )

        # Reset via null restores automatic_window and prunes context_windows.
        assert service.set_window_message({
            "model": "mine/known", "url": endpoint.url, "context_window": None,
        })["ok"]
        w_reset = service.window_message({"model": "mine/known"})
        assert w_reset["source"] == "endpoint" and w_reset["context_window"] == 65_536
        saved_toml = tomllib.loads(paths.models_file().read_text())
        assert "context_windows" not in saved_toml["mine"]
        session.run_turn("Short turn after reset.")
        assert len(model.calls) == 2

        # 6. Catalog server null reset removes empty [openai] table completely.
        openai_url = servers.catalog()["openai"]["url"]
        assert service.set_window_message({
            "model": "openai/prism", "url": openai_url, "context_window": 64_000,
        })["ok"]
        assert "openai" in tomllib.loads(paths.models_file().read_text())
        assert service.set_window_message({
            "model": "openai/prism", "url": openai_url, "context_window": None,
        })["ok"]
        assert "openai" not in tomllib.loads(paths.models_file().read_text())


def test_non_reasoning_directory_evidence_and_user_override(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", NEW_KEY)
    directory.listing(servers.catalog()["openai"]["url"], NEW_KEY, server="openai", fetch=lambda _: [
        {"id": "plain-chat-model", "context_window": 128_000, "reasoning": False},
        {"id": "thinking-model", "context_window": 200_000, "reasoning": True},
    ])
    directory._saved_reports.clear()
    assert servers.resolve("openai/thinking-model")[0].capabilities.reasoning is True
    entry = servers.table()["openai"]
    srv = servers.ModelServer("openai", entry, "plain-chat-model", refresh=False)
    assert srv.reasoning_efforts == []
    capability = features.effort_capability("openai/plain-chat-model", srv)
    assert capability["status"] == "verified_none" and capability["values"] == []
    # Explicit models.toml override wins over published reasoning=false.
    override_entry = {
        **entry,
        "models": {
            **entry.get("models", {}), "plain-chat-model": {"reasoning_efforts": ["low"]},
        },
    }
    srv_override = servers.ModelServer(
        "openai", override_entry, "plain-chat-model", refresh=False,
    )
    assert srv_override.reasoning_efforts == ["low"]


def test_first_party_limits_reject_invalid_numbers_bounds_and_ids_after_reopen(monkeypatch):
    import json
    from components.model.providers import openai
    from components.model.limits import TokenLimits

    monkeypatch.setenv("OPENAI_API_KEY", NEW_KEY)
    url = servers.catalog()["openai"]["url"]
    invalid = (50.0, "50", True, float("nan"), 0, -1, 2**53, float("inf"))
    raw = [{"id": f"bad-{i}", "context_window": value, "max_input_tokens": value,
            "max_output_tokens": value} for i, value in enumerate(invalid)]
    raw += [{"id": "bad\nname", "context_window": 50000},
            {"id": "whole", "context_window": 50000, "max_input_tokens": 20000, "max_output_tokens": 8000},
            {"id": "invalid-parts", "context_window": 50000, "max_input_tokens": 80000,
             "max_output_tokens": -1},
            {"id": "huge-output", "context_window": 50000, "max_output_tokens": 50001}]
    rows = directory.listing(url, NEW_KEY, server="openai", fetch=lambda _: openai.api_rows({"data": raw}))
    connection = directory.connection_key(url, "openai", NEW_KEY)
    directory._saved_reports.clear()
    reopened = directory.inventory(connection)
    assert len(reopened) == len(rows) == len(raw) - 1
    for source in ({row["id"]: row for row in rows}, reopened):
        assert "bad\nname" not in source
        for i in range(len(invalid)):
            assert TokenLimits.read(source[f"bad-{i}"]).as_dict() == {}
            assert source[f"bad-{i}"] == {"id": f"bad-{i}", "context_window": None}
        assert TokenLimits.read(source["whole"]) == TokenLimits(50000, 20000, 8000)
        assert TokenLimits.read(source["invalid-parts"]) == TokenLimits(50000)
        assert TokenLimits.read(source["huge-output"]) == TokenLimits(50000)
    cache = directory.windows_file()
    data = json.loads(cache.read_bytes())
    data["connections"][connection]["models"]["whole"]["id"] = "wrong-id"
    cache.write_text(json.dumps(data), encoding="utf-8")
    directory._saved_reports.clear()
    assert not directory.reported(url, "whole", connection).context_window
