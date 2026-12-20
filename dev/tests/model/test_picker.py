'''The model picker controls discoverability. It never changes admission or credentials.'''

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
import tomllib

import pytest

from components.model import connect, directory, picker, servers
from components.model.service import ModelService
from model_key_fixture import NEW_KEY, context_picker_fixture, picker_directory
from operating_system import home_lock
import paths
import settings


def available(name, models):
    server = servers.find(name)
    return picker.describe(server, [dict(id=m) if isinstance(m, str) else m for m in models])


def test_cloud_starters_and_passive_reasoning_are_separate_from_the_complete_roster(monkeypatch):
    def no_network(*args, **kwargs):
        pytest.fail("The picker only needs the supplied roster and local capability evidence")

    monkeypatch.setattr(directory, "server_version", no_network)
    monkeypatch.setattr(servers, "make_client", no_network)
    with context_picker_fixture(monkeypatch) as (cloud, _):
        names = ["classic-fast", "classic", "speech-preview", "special-search-api",
                 "prism-standard", "prism", "prism-flex", "prism-small",
                 *(f"snapshot-{year}-12-15" for year in range(2000, 2075))]
        cloud.models = names
        api = ModelService()
        row = api.set_key_message({"name": "openai", "key": NEW_KEY})["directory"]
        assert row["models"] == ["openai/" + n for n in names]
        assert set(row["picker"]["suggested"]) == {
            "openai/prism", "openai/prism-flex",
        }
        assert set(row["picker"]["reasoning"]) == {
            *row["picker"]["suggested"], "openai/prism-standard", "openai/prism-small",
        }
        assert row["picker"]["saved"] is None
        assert [r[0] for r in cloud.seen] == ["/v1/models"]
    assert available("openai", [
        {"id": name, "reasoning": False} for name in ("classic", "classic-fast")
    ])["suggested"] == ["openai/classic", "openai/classic-fast"]
    assert available("openai", ["variant-2026-12-15"])["suggested"] == ["openai/variant-2026-12-15"]
    entries = [f"org/m{i}" for i in range(70)]
    assert available("ollama", entries)["suggested"] == entries
    assert available("mine", entries)["suggested"] == ["mine/" + n for n in entries]


def test_aggregator_shortlist_uses_live_reasoning_and_provider_priority():
    models = [*("org/legacy-" + str(i) for i in range(4)),
              "anthropic/rhyme", "deepseek/swift-next", "google/aurora", "openai/prism"]
    rows = [{"id": name, "reasoning": i >= 4, "priority": 10 - i}
            for i, name in enumerate(models)]
    picks = available("openrouter", rows)
    assert picks["suggested"] == ["openrouter/" + name for name in reversed(models[4:])]
    assert set(picks["suggested"]).issubset(picks["reasoning"])
    assert available("openrouter", rows[:-1])["suggested"] == picks["suggested"][1:]


def test_passive_provider_levels_and_custom_starting_set():
    rows = [{"id": f"family{i}-model", "supported_reasoning_levels": [{"effort": "persistent"}]}
            for i in range(72)]
    rows += [{"id": "helper", "supported_reasoning_levels": [{"effort": "ultra"}]},
             {"id": "dated-2026-12-15", "supported_reasoning_levels": [{"effort": "high"}]}]
    versions = [{**row, "id": f"model-{i}"} for i, row in enumerate(rows[:72])]
    assert available("openai_chatgpt", versions)["suggested"] == ["openai_chatgpt/model-71"]
    info = available("openai_chatgpt", rows)
    assert len(info["reasoning"]) == 73
    assert len(info["suggested"]) == 4
    assert "openai_chatgpt/helper" not in info["reasoning"]
    assert "openai_chatgpt/dated-2026-12-15" in info["reasoning"]
    assert "openai_chatgpt/dated-2026-12-15" not in info["suggested"]
    paths.models_file().write_text(
        '[office]\nurl = "http://localhost"\nsuggested_models = ["b"]\n', encoding="utf-8",
    )
    assert available("office", ["a", "b", "c", "d", "e"])["suggested"] == ["office/b"]


def test_empty_reset_and_saved_picker_do_not_reroute(monkeypatch):
    with context_picker_fixture(monkeypatch) as (cloud, _):
        config = settings.Config()
        service = ModelService(config)
        models = paths.models_file().read_bytes()
        roster = service.set_key_message({"name": "openai", "key": NEW_KEY})["directory"]
        assert roster["picker"]["saved"] is None
        cached = {"server": "openai", "cached": True}

        def save(previous, selected):
            request = {"server": "openai", "previous": previous, "models": selected}
            assert service.set_picker_message(request) == {"ok": True}
            row = service.models_message(cached)["servers"][0]
            assert row["models"] == roster["models"]
            assert row["picker"]["saved"] == selected
            assert ModelService(config).servers_message({})["default"] == "mine/starter"

        custom = ["openai/unknown-preview"]
        save(None, custom)
        save(None, custom)
        # A stale browser should not undo the terminal's change.
        assert "changed elsewhere" in picker.save("openai", None, [])
        assert servers.resolve("openai/prism", refresh=False)[1] == "prism"
        assert connect.model_route({"model": "openai/private-name"})[-1] == "private-name"
        save(custom, [])
        save([], None)
        assert paths.models_file().read_bytes() == models
        assert len(cloud.seen) == 1


def test_edit_preserves_comments_multiline_headers_tui_and_later_settings():
    intro = "model = 'ollama-local'\nnotice = '''\n[model_picker]\nother = [42]\n'''\n"
    header = '["model_picker"] # keep section comment\n'
    rest = '# owner\nother = ["stock"]\n[tui] # workspace\nmouse = "off"\n'
    cfg = paths.config_file()
    cfg.write_text(intro + header + 'openai = [\n  "old",\n]\n' + rest, encoding="utf-8")
    selected = ['openai/模型', 'openai/org/a"b', 'openai/[labels]#1']
    assert picker.save("openai", ["openai/old"], selected) is None
    text = cfg.read_text(encoding="utf-8")
    assert text.startswith(intro + header) and text.endswith(rest)
    assert tomllib.loads(text)["model_picker"]["openai"] == ['模型', 'org/a"b', '[labels]#1']
    settings.save({**settings.load(), "model": "updated"})
    assert picker.preferences() == ({"openai": ['模型', 'org/a"b', '[labels]#1'], "other": ["stock"]}, None)
    assert picker.save("openai", selected, None) is None
    assert picker.preferences() == ({"other": ["stock"]}, None)
    assert tomllib.loads(cfg.read_text(encoding="utf-8"))["tui"] == {"mouse": "off"}


@pytest.mark.parametrize("body", [b"[model_picker", b"model_picker = 7", b"[model_picker]\nopenai = 9",
                                  b"[model_picker]\nopenai = [1]", b'model = "\xff"\n'])
def test_invalid_config_is_reported_and_preserved(body):
    path = paths.config_file()
    path.write_bytes(body)
    assert picker.preferences()[1]
    assert picker.save("openai", None, ["openai/a"])
    assert path.read_bytes() == body


def test_busy_home_failed_write_and_invalid_requests_leave_the_original_file(paths, monkeypatch):
    file = paths.home / "config.toml"
    body = b'# original\n'
    file.write_bytes(body)
    save = ModelService().set_picker_message
    req = {"server": "openai", "previous": None, "models": ["openai/one"]}
    for fields in ({"server": "unknown"}, {"models": ["wrong/name"]}, {"models": ["openai/"]},
                   {"previous": 1}, {"models": True}, {"models": [None]},
                   {"models": ["openai/a", "openai/a"]}, {"models": ["openai/a\nb"]}):
        assert not save({**req, **fields})["ok"]
    assert not save({"server": "openai"})["ok"]
    with home_lock.acquire_maintenance_lock(paths):
        assert not save(req)["ok"]

    def fail(*args, **kwargs):
        raise OSError("Full disk")

    monkeypatch.setattr(settings, "write", fail)
    assert "Full disk" in save(req)["error"]
    assert file.read_bytes() == body


def test_simultaneous_editors_merge_across_servers_and_detect_same_server_conflicts():
    start = Barrier(4)

    def save(name, model):
        start.wait(timeout=5)
        return picker.save(name, None, [model])

    with ThreadPoolExecutor(4) as workers:
        results = list(workers.map(save, ("openai", "openai", "google", "ollama"),
                                   ("openai/a", "openai/b", "google/xyz", "org/local")))
    assert results.count(None) == 3
    assert "changed elsewhere" in next(e for e in results if e)
    saved, error = picker.preferences()
    assert not error
    assert saved.pop("openai") in (["a"], ["b"])
    assert saved == {"google": ["xyz"], "ollama": ["org/local"]}


def test_saving_while_a_directory_is_in_flight_reuses_the_reply_with_current_preferences(monkeypatch):
    started, release = Event(), Event()
    seen = []

    def list_models(*args, **kwargs):
        seen.append(True)
        started.set()
        assert release.wait(5)
        return [{"id": "a"}, {"id": "b"}]

    paths.models_file().write_text('[office]\nurl = "http://localhost"\n', encoding="utf-8")
    monkeypatch.setattr(connect, "listing", list_models)
    request = {"server": "office", "cached": True}
    service = ModelService()
    with ThreadPoolExecutor(4) as workers:
        replies = [workers.submit(service.models_message, request) for _ in range(4)]
        try:
            assert started.wait(3)
            assert picker.save("office", None, ["office/a"]) is None
        finally:
            release.set()
        for reply in replies:
            row = reply.result()["servers"][0]
            assert row["picker"]["saved"] == ["office/a"]
            assert row["models"] == ["office/a", "office/b"]
    # A client's filter controls cannot mutate the directory's cached suggestions.
    row["picker"]["saved"].clear()
    row["picker"]["suggested"].clear()
    row["models"].clear()
    fresh = service.models_message(request)["servers"][0]
    assert fresh["picker"]["saved"] == ["office/a"]
    assert fresh["models"] == fresh["picker"]["suggested"] == ["office/a", "office/b"]
    assert len(seen) == 1


@pytest.mark.parametrize("original", [
    'model_picker = { openai = ["old"], google = ["g"] }',
    'model_picker.openai = ["old"]\r\nmodel_picker.google = ["g"]',
    '[model_picker] # editable\r\nopenai = ["old"]\r\ngoogle = ["g"]',
])
def test_quoted_inline_and_dotted_assignments_keep_other_settings_and_line_endings(original):
    path = paths.config_file()
    tail = b'\r\n[tui]\r\nmouse = "off"\r\n'
    path.write_bytes(original.encode("utf-8") + tail)
    assert picker.save("openai", ["openai/old"], ["openai/org/test"]) is None
    assert picker.save("ollama", None, ["visible"]) is None
    assert picker.save("google", ["google/g"], None) is None
    assert picker.preferences() == ({"openai": ["org/test"], "ollama": ["visible"]}, None)
    assert path.read_bytes().endswith(tail)
    assert b"\n" not in path.read_bytes().replace(b"\r\n", b"")


def test_named_probe_marks_starting_choices_and_retains_every_server_row():
    with picker_directory() as provider:
        paths.models_file().write_text(f'[openai]\nurl = "{provider.url}"\n', encoding="utf-8")
        service = ModelService()

        def shortlisted():
            reply = service.probe_message({"name": "openai"})
            assert [row["id"] for row in reply["models"]] == provider.models
            return [row["id"] for row in reply["models"] if row["in_picker"]]

        assert shortlisted() == ["prism-flex", "prism", "prism-flash"]
        assert picker.save("openai", None, ["openai/classic"]) is None
        assert shortlisted() == ["classic"]
        assert picker.save("openai", ["openai/classic"], []) is None
        assert shortlisted() == []
        assert [path for path, _, _ in provider.seen] == ["/v1/models"] * 3


def test_early_picker_does_not_treat_a_saved_window_as_a_cloud_suggestion(discovered):
    paths.models_file().write_text(
        '[openai]\n[openai.context_windows."https://api.openai.com/v1"]\n'
        '"classic" = 8192\n', encoding="utf-8",
    )
    service = ModelService()

    def read():
        reply = service.servers_message({})
        return next(row for row in reply["servers"] if row["name"] == "openai")

    row = read()
    assert "classic" in row["models"] and "openai/classic" not in row["picker"]["suggested"]
    assert "openai/prism-flex" in row["picker"]["suggested"]
    assert picker.save("openai", None, ["openai/classic"]) is None
    assert read()["picker"]["saved"] == ["openai/classic"]


def test_google_directory_keeps_all_methods_but_only_shortlists_the_current_family(monkeypatch):
    import httpx2

    from components.model.service import server_row
    from test_provider_plugins import intercept, reboot

    catalog = servers.catalog()
    monkeypatch.setitem(servers.CACHE, "shipped", {
        **catalog, "google": {**catalog["google"], "title": "Google Aurora"},
    })
    flagship = ["aurora-4-" + suffix for suffix in ("north", "south", "east", "west", "flash")]
    other = ["side-4-26b-a4b-it", "side-4-31B-it", "side-4", "aurora-3.8-flash-lite-preview",
             "aurora-flash-latest", "aurora-4-Flash-mini", "aurora-4-tts", "aurora-3-flash",
             "aurora-4-north-2026-12-18", "aurora-4-unavailable", "aurora-4-index"]
    names = other + flagship
    methods = {"aurora-4-unavailable": [], "aurora-4-index": ["embedContent"]}

    def response(request):
        assert request.url.path == "/v1beta/models"
        return httpx2.Response(200, json={"models": [
            {"name": "models/" + name, "inputTokenLimit": 1_048_576,
             "supportedGenerationMethods": methods.get(name, ["generateContent"]),
             "thinking": True if name != "aurora-4-flash" else None}
            for name in names
        ]})

    intercept(monkeypatch, response)
    server = servers.find("google")
    row = server_row(server, NEW_KEY)
    assert row["models"] == ["google/" + model for model in names]
    assert row["picker"]["suggested"] == ["google/" + model for model in flagship]
    assert "google/aurora-4-unavailable" not in row["picker"]["reasoning"]
    reboot()
    intercept(monkeypatch, lambda request: httpx2.Response(503))
    offline = server_row(server, NEW_KEY)
    assert offline["error"]
    assert offline["models"] == row["models"]
    assert offline["picker"] == row["picker"]


def test_bare_size_labels_only_yield_to_eligible_peer_deployments():
    def shortlist(*names):
        return available("openai", names)["suggested"]

    assert shortlist("small", "big") == ["openai/big"]
    assert shortlist("small") == ["openai/small"]
    assert shortlist("small", {"id": "other", "reply_capable": False}) == ["openai/small"]
    assert shortlist("mini", "ember-flash") == ["openai/ember-flash"]


def test_local_size_labels_are_not_cloud_tiers():
    def shortlist(*names):
        return available("ollama", names)["suggested"]

    assert shortlist("small", "big") == ["small", "big"]
    assert shortlist("small") == ["small"]
    assert shortlist("small", "ember-small", {"id": "other", "reply_capable": False}) == ["small", "ember-small"]
    assert shortlist("ember-small") == ["ember-small"]
    assert shortlist("mini", "ember-flash") == ["mini", "ember-flash"]


def test_shortlist_orders_numeric_generations_on_either_side_of_the_tier():
    from components.model.providers import anthropic

    names = ["verse-poem-4-9", "verse-4.8-poem", "verse-poem-4-10", "verse-3.1-story",
             "verse-haiku-5", "verse-story-latest"]
    rows = anthropic.parse({"data": [{"id": name} for name in names]})
    assert available("anthropic", rows)["suggested"] == [
        "anthropic/verse-poem-4-10", "anthropic/verse-3.1-story",
    ]


def test_versioned_peers_outrank_snapshot_alias_size_and_utility_variants():
    from components.model.providers import deepseek, openai

    peers = ["prism-6.2-rose", "prism-6.3-skies"]
    others = ["prism-6.1-rose", "prism-6.2-rose-preview", "prism-rose-latest", "prism-6.3-skies-1214",
              "prism-6.3-skies-20261214", "prism-6.3-7.5b", "prism-6.3-light-8x7B",
              *("prism-6.3-" + variant for variant in
                ("lite", "mini", "nano", "small", "haiku", "embeddings", "image"))]
    rows = openai.account_rows({"models": [
        {"slug": name, "supported_reasoning_levels": [{"effort": "high"}],
         "visibility": "list"} for name in [*others, *peers]
    ]})
    for server in ("openai", "openai_chatgpt"):
        assert available(server, rows)["suggested"] == [server + "/" + name for name in peers]

    rows = deepseek.parse({"data": [
        {"id": "ocean-" + name, "effort": {"supported_levels": ["high"]}}
        for name in ("pro", "flash", "flash-lite", "flash-2026-12-14")
    ]})
    assert available("deepseek", rows)["suggested"] == ["deepseek/ocean-pro", "deepseek/ocean-flash"]


@pytest.mark.parametrize("name", ["ollama", "mine", "openrouter", "anthropic", "xai"])
def test_shortlist_preserves_unknown_generalists_without_shortlisting_utility_models(name):
    if name == "mine":
        paths.models_file().write_text('[mine]\nurl = "http://studio.lan:8080/v1"\n', encoding="utf-8")
    rows = [{"id": "jet-2.5-flash"}, {"id": "jet-2.5-mini"}, {"id": "jet-latest"},
            {"id": "retired", "upgrade": "jet-2.5-flash"}, {"id": "audio", "reply_capable": False},
            {"id": "embed", "utilities": ["stt"]}, {"id": "tiny-32B:Q8"}]
    expected = ["jet-2.5-flash"]
    if name in ("ollama", "mine"):
        expected.extend(("jet-2.5-mini", "tiny-32B:Q8"))
    assert available(name, rows)["suggested"] == [connect.full_name(name, model) for model in expected]
    assert available(name, ["jet-latest"])["suggested"] == [connect.full_name(name, "jet-latest")]


@pytest.mark.parametrize("name,models", [
    ("ollama", ["qwen3:32b", "llama3.3:70b"]),
    ("ollama", ["llama3.3:latest"]),
    ("lm_studio", ["qwen3-30b-a3b"]),
    ("llama_cpp", ["Llama-3.3-70B-Instruct-Q4_K_M"]),
    ("mine", ["ornith-1.5-35b"]),
    ("anthropic", ["claude-opus-4-20250514", "claude-sonnet-4-20250514", "claude-3-5-haiku-20241022"]),
])
def test_first_connection_recommends_installed_or_dated_only_models(name, models):
    from components.model.providers import anthropic, local

    if name == "mine":
        paths.models_file().write_text('[mine]\nurl = "http://rig.lan:8080/v1"\n', encoding="utf-8")
    server = servers.find(name)
    rows = [{"id": model} for model in models]
    if name == "ollama":
        for row in rows:
            row.update(local.parse_ollama_show({"capabilities": ["completion"]}))
    if name == "anthropic":
        rows = anthropic.parse({"data": rows})
    expected = models[:2] if name == "anthropic" else models
    assert available(name, rows)["suggested"] == [connect.full_name(name, model) for model in expected]
    setup = picker.for_setup(server, rows)
    assert [m["id"] for m in setup if m["in_picker"]] == expected
    assert [m["id"] for m in setup if m["recommended"]] == expected[:1]


@pytest.mark.parametrize("model", ["llama-3.2:latest", "llama-3.2", "llama:latest"])
def test_latest_needs_an_independent_eligible_numbered_alternative(model):
    rows = [{"id": model}, {"id": "llama-4", "reply_capable": False}]
    only, other = picker.for_setup(servers.find("ollama"), rows)
    assert only["in_picker"] and only["recommended"]
    assert not other["in_picker"] and not other["recommended"]
    assert available("ollama", [*rows, "llama-5"])["suggested"] == ["llama-5"]


def test_cloud_fallback_prefers_dated_then_economy_then_limited_replies():
    rows = [{"id": "audio", "reply_capable": False}, {"id": "encoder", "utilities": ["stt"]}]
    assert available("openai", rows)["suggested"] == []
    for row in ({"id": "plain", "capabilities": {"tool_calling": False}},
                {"id": "chat-mini"}, {"id": "chat-20250104"}, {"id": "chat"}):
        rows.append(row)
        assert available("openai", rows)["suggested"] == ["openai/" + row["id"]]
